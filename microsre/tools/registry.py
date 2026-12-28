"""统一管理工具注册、定义查询与同步执行。"""

import json
import time
from collections import deque
from collections.abc import Callable, Iterable, Sequence
from concurrent.futures import FIRST_COMPLETED, Future, ThreadPoolExecutor, wait
from copy import deepcopy
from dataclasses import dataclass, field, replace
from functools import partial
from itertools import groupby
from threading import Event
from typing import Any, cast

from jsonschema.protocols import Validator
from pydantic import BaseModel, JsonValue, ValidationError

from microsre.agent.messages import TerminalAction, ToolCall, ToolErrorCode, ToolResult
from microsre.agent.stats import ExecutionStats
from microsre.diagnosis.evidence import EvidenceStore
from microsre.tools.base import (
    DEFAULT_MAX_CONCURRENCY,
    TimeoutAwareTool,
    Tool,
    ToolArgumentError,
    ToolDefinition,
    describe_tool,
    resolve_tool_timeout,
    validate_tool_name,
)
from microsre.tools.builtin import TERMINAL_TOOL_TYPES, builtin_factories
from microsre.tools.builtin.read_evidence import ReadEvidence
from microsre.tools.builtin.submit_report import SubmitReport
from microsre.tools.schema import compile_schema


@dataclass(frozen=True, slots=True)
class RegisteredTool:
    """复用注册时确定的工具、超时、模型定义和参数校验器。"""

    tool: Tool = field(repr=False)
    timeout_seconds: float
    supports_concurrency: bool
    provides_evidence: bool
    terminal: bool
    concurrency_group: object | None = field(repr=False)
    _definition: ToolDefinition = field(repr=False)
    _validator: type[BaseModel] | Validator = field(repr=False)

    @property
    def definition(self) -> ToolDefinition:
        """按需复制嵌套的参数 Schema，单纯查找工具时无需复制。"""
        return deepcopy(self._definition)


@dataclass(slots=True)
class _PreparedCall:
    """一项已通过校验和判重的请求，仅执行它的线程会设置 started。"""

    index: int
    call: ToolCall
    entry: RegisteredTool
    arguments: dict[str, Any]
    started: bool = False


class ToolRegistry:
    """按名称注册和执行工具，可为不同调查复用已校验的注册记录。"""

    def __init__(
        self,
        tools: Iterable[Tool] | None = None,
        *,
        max_concurrency: int = DEFAULT_MAX_CONCURRENCY,
        stats: ExecutionStats | None = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        """默认注册全部内置工具。显式传入的工具序列作为完整清单，空序列保持为空。"""
        if type(max_concurrency) is not int or max_concurrency < 1:
            raise ValueError("max_concurrency 必须是正整数")
        self.evidence_store: EvidenceStore | None = None
        self._max_concurrency = max_concurrency
        self._entries: dict[str, RegisteredTool] = {}
        self._stats = stats if stats is not None else ExecutionStats()
        self._clock = clock
        self._last_signature: tuple[str, str] | None = None
        self._consecutive_count = 0
        if tools is None:
            tools = (factory() for factory in builtin_factories().values())
        for tool in tools:
            self.register(tool)

    @property
    def max_concurrency(self) -> int:
        """返回同一批次允许同时执行的工具数量上限。"""
        return self._max_concurrency

    def for_run(
        self,
        stats: ExecutionStats,
        *,
        clock: Callable[[], float] | None = None,
        evidence_store: EvidenceStore | None = None,
    ) -> "ToolRegistry":
        """保持已注册工具及顺序不变，只隔离本次执行状态并绑定会话证据。"""
        registry = ToolRegistry(
            (),
            max_concurrency=self.max_concurrency,
            stats=stats,
            clock=self._clock if clock is None else clock,
        )
        registry._entries = self._entries.copy()
        registry.evidence_store = evidence_store if evidence_store is not None else EvidenceStore()
        # 只替换会话工具的实例，保留显式注册顺序和已校验的定义缓存。
        for tool_type in (ReadEvidence, SubmitReport):
            registered = registry.get(tool_type.name)
            if registered is not None and type(registered.tool) is tool_type:
                registry._entries[tool_type.name] = replace(
                    registered, tool=tool_type(registry.evidence_store)
                )
        return registry

    @property
    def can_read_evidence(self) -> bool:
        """检查当前清单能否回读证据，避免省略无法恢复的记录。"""
        return ReadEvidence.name in self._entries

    def register(self, tool: Tool) -> None:
        """校验名称、超时和参数定义，全部成功后才写入记录。"""
        name = tool.name
        validate_tool_name(name)
        if name in self._entries:
            raise ValueError(f"工具名称重复：{name}")
        if name == ReadEvidence.name and type(tool) is not ReadEvidence:
            raise ValueError("read_evidence 是内置证据读取工具的保留名称")

        timeout = resolve_tool_timeout(tool)
        definition = describe_tool(tool)
        parameters = tool.parameters
        # 只信任这三个本地实现，外部工具的名称、属性及 Schema 均不能授予终止能力。
        terminal = type(tool) in TERMINAL_TOOL_TYPES
        if terminal and name != type(tool).name:
            raise ValueError("终止工具不能更改注册名称")
        if isinstance(tool, ReadEvidence) and name != ReadEvidence.name:
            raise ValueError("证据读取工具不能更改注册名称")
        self._entries[name] = RegisteredTool(
            tool=tool,
            timeout_seconds=timeout,
            supports_concurrency=getattr(tool, "supports_concurrency", False) is True,
            provides_evidence=not terminal and getattr(tool, "provides_evidence", False) is True,
            terminal=terminal,
            concurrency_group=getattr(tool, "concurrency_group", None),
            _definition=definition,
            _validator=(
                compile_schema(definition["parameters"])
                if isinstance(parameters, dict)
                else parameters
            ),
        )

    def get(self, name: str) -> RegisteredTool | None:
        """按原名称查找注册记录，未知工具返回 None。"""
        return self._entries.get(name)

    def get_definitions(self) -> list[ToolDefinition]:
        """按注册顺序返回独立的工具定义副本，供一次模型请求使用。"""
        return [entry.definition for entry in self._entries.values()]

    def list_names(self) -> list[str]:
        """按注册顺序返回工具名称列表。"""
        return list(self._entries)

    @property
    def terminal_actions(self) -> tuple[TerminalAction, ...]:
        """按注册顺序返回受信的终止动作，不含同名普通工具。"""
        return tuple(
            cast(TerminalAction, name) for name, entry in self._entries.items() if entry.terminal
        )

    def terminal_action(self, calls: Sequence[ToolCall]) -> TerminalAction | None:
        """检测批次中任一受信终止请求，包括需要整批拒绝的混合调用。"""
        for call in calls:
            entry = self.get(call.name)
            if entry is not None and entry.terminal:
                return cast(TerminalAction, call.name)
        return None

    def execute(self, call: ToolCall) -> ToolResult:
        """单个请求和批量请求使用相同的校验、判重和执行路径。"""
        return self.execute_batch([call])[0]

    def execute_for_step(self, calls: Sequence[ToolCall], *, round_number: int) -> list[ToolResult]:
        """执行本轮请求，整批配对通过后按请求顺序为可取证的成功结果编号。"""
        if type(round_number) is not int or round_number < 1:
            raise ValueError("round_number 必须为正整数")
        call_ids = [call.tool_call_id for call in calls]
        if len(set(call_ids)) != len(call_ids):
            raise ValueError("同一轮的工具调用标识不能重复")

        results = self.execute_batch(calls)
        # 一次核对数量、顺序和标识，防止批次末尾错配却已保存了前几条证据。
        if [result.tool_call_id for result in results] != call_ids:
            raise ValueError("工具结果与本轮请求不匹配")
        if self.evidence_store is None:
            return results

        for call, result in zip(calls, results, strict=True):
            entry = self.get(call.name)
            if result.status == "success" and entry is not None and entry.provides_evidence:
                result.evidence_id = self.evidence_store.save(
                    tool_name=call.name,
                    tool_call_id=call.tool_call_id,
                    round_number=round_number,
                    result=result.result,
                )
        return results

    def execute_batch(self, calls: Sequence[ToolCall]) -> list[ToolResult]:
        """先按请求顺序准备整批，再有界执行，最终按原始索引汇总。"""
        results: dict[int, ToolResult] = {}
        pending: list[_PreparedCall] = []
        self._stats.tool_call_count += len(calls)
        # 先检查整批，避免拒绝终止动作前已经执行了查询或改变了连续判重状态。
        if len(calls) > 1 and self.terminal_action(calls) is not None:
            return [
                _failure(call, "invalid_arguments", "终止工具必须单独调用，本批次未执行")
                for call in calls
            ]
        for index, call in enumerate(calls):
            try:
                item = self._prepare(index, call)
            except Exception as exc:
                # 校验器自身出错也要隔离，且不能将原始参数或异常文本交给模型。
                results[index] = _execution_error(call, exc)
                continue
            if isinstance(item, ToolResult):
                results[index] = item
            else:
                pending.append(item)

        try:
            # 未声明并发能力的工具独占执行，前后两个并发区间不能越过它。
            for parallel, group in groupby(pending, key=lambda job: job.entry.supports_concurrency):
                jobs = list(group)
                if parallel and self.max_concurrency > 1 and len(jobs) > 1:
                    self._execute_parallel(jobs, results)
                else:
                    for job in jobs:
                        results[job.index] = self._execute_prepared(job)
        finally:
            # 工作线程全部结束后才读标记，中断时也只计实际进入工具的请求。
            self._stats.tool_execution_count += sum(job.started for job in pending)
        return [results[index] for index in range(len(calls))]

    def _prepare(self, index: int, call: ToolCall) -> _PreparedCall | ToolResult:
        """按注册时的约束校验参数，对实际要执行的内容判重。"""
        entry = self.get(call.name)
        if entry is None:
            return _failure(call, "unknown_tool", f"未找到工具 {call.name}")
        # 校验器和工具可能修改嵌套参数，消息历史必须保留原始请求。
        arguments = deepcopy(call.arguments)
        validator = entry._validator
        if isinstance(validator, type):
            try:
                params = validator.model_validate(arguments, strict=True, extra="forbid")
            except ValidationError as exc:
                issues = []
                for issue in exc.errors(include_input=False):
                    # 只接受工具显式提供的安全提示，不转发校验器消息或错误上下文。
                    error = issue.get("ctx", {}).get("error")
                    if isinstance(error, ToolArgumentError) and error.hint:
                        issues.append(error.hint)
                    elif issue["type"] == "extra_forbidden" and issue["loc"] == (
                        "timeout_seconds",
                    ):
                        issues.append("请移除 timeout_seconds，工具超时仅由本地实现配置")
                    elif issue["type"] == "extra_forbidden":
                        # 未声明的字段名也来自模型，不能把它当成安全字段路径回显。
                        issues.append("存在未声明的字段（extra_forbidden），请按工具定义提交")
                    elif entry.terminal:
                        field_name = ".".join(map(str, issue["loc"])) or "arguments"
                        hint = _TERMINAL_HINTS.get(issue["type"], "请核对字段格式及取值")
                        issues.append(f"{field_name}（{hint}）")
                    else:
                        field_name = ".".join(map(str, issue["loc"])) or "arguments"
                        issues.append(f"{field_name} ({issue['type']})")
                return _failure(call, "invalid_arguments", "参数错误：" + "、".join(issues))
            arguments = params.model_dump()
            normalized = params.model_dump(mode="json")
        else:
            # JSON Schema 的 default 只作说明，不向调用中插入模型没有提供的参数。
            if "timeout_seconds" in arguments or not validator.is_valid(arguments):
                return _failure(call, "invalid_arguments", "工具参数不符合 JSON Schema")
            normalized = arguments

        try:
            signature = json.dumps(normalized, sort_keys=True, allow_nan=False)
        except ValueError:
            return _failure(call, "invalid_arguments", "工具参数无法编码为有效 JSON")
        if not entry.terminal and self._is_duplicate(call.name, signature):
            return _failure(call, "duplicate_call", "相同工具和参数已连续执行三次，请调整查询条件")

        return _PreparedCall(index, call, entry, arguments)

    def _is_duplicate(self, name: str, normalized_json: str) -> bool:
        """按键排序后判重，拒绝第四次及以后连续重复的请求。"""
        signature = (name, normalized_json)
        if signature != self._last_signature:
            self._last_signature = signature
            self._consecutive_count = 0
        self._consecutive_count += 1
        return self._consecutive_count > 3

    def _execute_parallel(self, jobs: list[_PreparedCall], results: dict[int, ToolResult]) -> None:
        """仅提交可立即执行的队首，任一任务完成后即可补位。"""
        stopped = Event()

        def run(job: _PreparedCall) -> ToolResult | None:
            """工作线程可能早于首批提交结束就收到中断，及时阻止其他任务启动。"""
            if stopped.is_set():
                return None
            try:
                return self._execute_prepared(job)
            except KeyboardInterrupt:
                stopped.set()
                raise

        ready = _execution_queues(jobs)
        limit = min(self.max_concurrency, len(ready))
        running: dict[Future[ToolResult | None], deque[_PreparedCall]] = {}
        pool = ThreadPoolExecutor(max_workers=limit, thread_name_prefix="microsre-tool")
        try:
            while ready or running:
                while ready and len(running) < limit and not stopped.is_set():
                    queue = ready.popleft()
                    running[pool.submit(run, queue[0])] = queue
                done, _ = wait(running, return_when=FIRST_COMPLETED)
                for future in done:
                    queue = running.pop(future)
                    job = queue.popleft()
                    result = future.result()
                    if result is not None:
                        results[job.index] = result
                    if queue:
                        ready.append(queue)
        finally:
            # 中断时不再补位，取消未开始的任务，等待在途调用退出后才允许释放连接。
            stopped.set()
            pool.shutdown(wait=True, cancel_futures=True)

    def _execute_prepared(self, job: _PreparedCall) -> ToolResult:
        """只执行本项任务，异常脱敏后按原标识返回，不触碰判重状态和调查统计。"""
        call = job.call
        try:
            output = self._invoke(job)
            return ToolResult(tool_call_id=call.tool_call_id, status="success", result=output)
        except ToolArgumentError as exc:
            return _failure(call, "invalid_arguments", exc.hint or "工具拒绝了调用参数")
        except TimeoutError:
            return _failure(call, "tool_timeout", "工具执行超时")
        except Exception as exc:
            return _execution_error(call, exc)

    def _invoke(self, job: _PreparedCall) -> JsonValue:
        """仅计量工具执行阶段，达到注册时限后丢弃迟到的结果。"""
        tool = job.entry.tool
        timeout = job.entry.timeout_seconds
        invoke: Callable[[dict[str, Any]], JsonValue]
        if isinstance(tool, TimeoutAwareTool):
            invoke = partial(tool.execute_with_timeout, timeout_seconds=timeout)
        else:
            invoke = tool.execute

        started = self._clock()
        job.started = True
        try:
            output = invoke(job.arguments)
        except Exception as exc:
            # 超过时限才报告的普通 I/O 故障也按超时处理。
            if self._clock() - started >= timeout:
                raise TimeoutError from exc
            raise
        # 同步函数只有交还控制权后才能复核耗时。
        if self._clock() - started >= timeout:
            raise TimeoutError
        return output


def _execution_queues(jobs: list[_PreparedCall]) -> deque[deque[_PreparedCall]]:
    """独立任务各占一队，共享资源的任务按原始请求顺序共用一队。"""
    ready: deque[deque[_PreparedCall]] = deque()
    groups: dict[int, deque[_PreparedCall]] = {}
    for job in jobs:
        resource = job.entry.concurrency_group
        # 比较资源实例身份，不依赖工具名或资源自定义的相等、哈希行为。
        queue = deque() if resource is None else groups.setdefault(id(resource), deque())
        if not queue:
            ready.append(queue)
        queue.append(job)
    return ready


_TERMINAL_HINTS = {
    "missing": "缺少必填字段",
    "string_type": "必须是字符串",
    "string_too_short": "文本不能为空",
    "list_type": "必须是列表",
    "model_type": "必须是对象",
    "too_short": "列表条目不足，请检查最小数量",
    "too_long": "列表条目过多，请检查最大数量",
    "string_pattern_mismatch": "请按 E001 格式引用证据",
    "literal_error": "请使用工具定义中的枚举值",
}


def _execution_error(call: ToolCall, exc: Exception) -> ToolResult:
    """对工具与校验器的内部故障只报告类型。"""
    return _failure(call, "execution_error", f"工具执行失败（{type(exc).__name__}）")


def _failure(call: ToolCall, code: ToolErrorCode, message: str) -> ToolResult:
    """为未执行和执行失败的请求统一保留原始调用标识。"""
    return ToolResult(
        tool_call_id=call.tool_call_id, status="error", error_code=code, error=message
    )
