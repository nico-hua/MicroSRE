"""统一管理工具注册、定义查询与同步执行。"""

import json
import logging
import time
from collections import deque
from collections.abc import Callable, Iterable, Sequence
from concurrent.futures import FIRST_COMPLETED, Future, ThreadPoolExecutor, wait
from copy import deepcopy
from dataclasses import dataclass, field
from functools import partial
from itertools import groupby
from threading import Event
from typing import Any, cast

from jsonschema.protocols import Validator
from pydantic import BaseModel, JsonValue, ValidationError

from microsre.agent.messages import TerminalAction, ToolCall, ToolErrorCode, ToolResult
from microsre.context.budget import DEFAULT_TOOL_RESULT_THRESHOLD_TOKENS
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
from microsre.tools.compression import ToolResultCompressor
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


@dataclass(slots=True, repr=False)
class ToolRunState:
    """每次输入持有独立的判重状态和从会话恢复的证据，跨决策轮次复用。"""

    evidence_store: EvidenceStore = field(default_factory=EvidenceStore)
    last_signature: tuple[str, str] | None = None
    consecutive_count: int = 0

    def is_duplicate(self, name: str, normalized_json: str) -> bool:
        """按模型请求顺序判重，拒绝第四次及以后连续重复的请求。"""
        signature = (name, normalized_json)
        if signature != self.last_signature:
            self.last_signature = signature
            self.consecutive_count = 0
        self.consecutive_count += 1
        return self.consecutive_count > 3


@dataclass(slots=True)
class _PreparedCall:
    """一项已通过校验和判重的请求，与原始请求位置绑定。"""

    index: int
    call: ToolCall
    entry: RegisteredTool
    arguments: dict[str, Any]
    invoke: Callable[[dict[str, Any]], JsonValue]


class ToolRegistry:
    """按名称注册和执行工具，可为不同调查复用已校验的注册记录。"""

    def __init__(
        self,
        tools: Iterable[Tool] | None = None,
        *,
        max_concurrency: int = DEFAULT_MAX_CONCURRENCY,
        clock: Callable[[], float] = time.monotonic,
        compressor: ToolResultCompressor | None = None,
    ) -> None:
        """默认注册全部内置工具。显式传入的工具序列作为完整清单，空序列保持为空。"""
        if type(max_concurrency) is not int or max_concurrency < 1:
            raise ValueError("max_concurrency 必须是正整数")
        self._compressor = (
            compressor
            if compressor is not None
            else ToolResultCompressor(DEFAULT_TOOL_RESULT_THRESHOLD_TOKENS)
        )
        self._max_concurrency = max_concurrency
        self._entries: dict[str, RegisteredTool] = {}
        self._clock = clock
        if tools is None:
            tools = (factory() for factory in builtin_factories().values())
        for tool in tools:
            self.register(tool)

    @property
    def max_concurrency(self) -> int:
        """返回同一批次允许同时执行的工具数量上限。"""
        return self._max_concurrency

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

    def terminal_action(self, calls: Sequence[ToolCall]) -> TerminalAction | None:
        """检测批次中任一受信终止请求，包括需要整批拒绝的混合调用。"""
        for call in calls:
            entry = self.get(call.name)
            if entry is not None and entry.terminal:
                return cast(TerminalAction, call.name)
        return None

    def execute(self, call: ToolCall, *, state: ToolRunState | None = None) -> ToolResult:
        """单个请求和批量请求使用相同的校验、判重和执行路径。"""
        return self.execute_batch([call], state=state)[0]

    def execute_for_step(
        self, calls: Sequence[ToolCall], *, round_number: int, state: ToolRunState
    ) -> tuple[TerminalAction | None, list[ToolResult]]:
        """返回检测到的终止动作和有序结果。动作存在不代表执行成功。"""
        if type(round_number) is not int or round_number < 1:
            raise ValueError("round_number 必须为正整数")
        call_ids = [call.tool_call_id for call in calls]
        if len(set(call_ids)) != len(call_ids):
            raise ValueError("同一轮的工具调用标识不能重复")

        action, results = self._execute_batch(calls, state=state)
        # 一次核对数量、顺序和标识，防止批次末尾错配却已保存了前几条证据。
        if [result.tool_call_id for result in results] != call_ids:
            raise ValueError("工具结果与本轮请求不匹配")
        if action is not None:
            # 终止工具不取证，混合批次也已在调度前整批拒绝。
            return action, results

        store = state.evidence_store

        for call, result in zip(calls, results, strict=True):
            entry = self.get(call.name)
            if result.status == "success" and entry is not None and entry.provides_evidence:
                result.evidence_id = store.save(
                    tool_name=call.name,
                    tool_call_id=call.tool_call_id,
                    round_number=round_number,
                    result=result.result,
                )

        # 整批完整证据已落入当前证据库，只有可信的读取工具可用时才允许省略记录。
        reader = self.get(ReadEvidence.name)
        if reader is None or type(reader.tool) is not ReadEvidence:
            return None, results
        for index, (call, result) in enumerate(zip(calls, results, strict=True)):
            if not result.evidence_id:
                continue
            try:
                results[index] = self._compressor.compress(call.name, result, store)
            except Exception:
                # 压缩只是优化。保留原结果，不把异常正文、参数或证据写入日志。
                logging.getLogger(__name__).warning("工具结果压缩失败，保留原结果。")
        return None, results

    def execute_batch(
        self, calls: Sequence[ToolCall], *, state: ToolRunState | None = None
    ) -> list[ToolResult]:
        """直接执行工具并按序返回结果，未提供状态时仅在批内判重。"""
        _, results = self._execute_batch(calls, state=state or ToolRunState())
        return results

    def _execute_batch(
        self, calls: Sequence[ToolCall], *, state: ToolRunState
    ) -> tuple[TerminalAction | None, list[ToolResult]]:
        """统一识别终止动作，按请求顺序校验、判重，再有界执行。"""
        # 先检查整批，避免拒绝终止动作前已经执行了查询或改变了连续判重状态。
        action = self.terminal_action(calls)
        if action is not None and len(calls) > 1:
            return action, [
                _failure(call, "invalid_arguments", "终止工具必须单独调用，本批次未执行")
                for call in calls
            ]
        results: dict[int, ToolResult] = {}
        pending: list[_PreparedCall] = []
        for index, call in enumerate(calls):
            try:
                item = self._prepare(index, call, state)
            except Exception as exc:
                # 校验器自身出错也要隔离，且不能将原始参数或异常文本交给模型。
                results[index] = _execution_error(call, exc)
                continue
            if isinstance(item, ToolResult):
                results[index] = item
            else:
                pending.append(item)

        # 未声明并发能力的工具独占执行，前后两个并发区间不能越过它。
        for parallel, group in groupby(pending, key=lambda job: job.entry.supports_concurrency):
            jobs = list(group)
            if parallel and self.max_concurrency > 1 and len(jobs) > 1:
                self._execute_parallel(jobs, results)
            else:
                for job in jobs:
                    results[job.index] = self._execute_prepared(job)
        return action, [results[index] for index in range(len(calls))]

    def _prepare(
        self, index: int, call: ToolCall, state: ToolRunState
    ) -> _PreparedCall | ToolResult:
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
        if not entry.terminal and state.is_duplicate(call.name, signature):
            return _failure(call, "duplicate_call", "相同工具和参数已连续执行三次，请调整查询条件")

        tool = entry.tool
        invoke: Callable[[dict[str, Any]], JsonValue]
        # 只给两个本地实现注入证据库，工具名、外部 Schema 或自声明属性都不能取得它。
        if type(tool) is ReadEvidence or type(tool) is SubmitReport:
            invoke = partial(tool.execute, evidence_store=state.evidence_store)
        elif isinstance(tool, TimeoutAwareTool):
            invoke = partial(tool.execute_with_timeout, timeout_seconds=entry.timeout_seconds)
        else:
            invoke = tool.execute
        return _PreparedCall(index, call, entry, arguments, invoke)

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
        """只执行本项任务，异常脱敏后按原标识返回，不触碰判重状态。"""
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
        timeout = job.entry.timeout_seconds
        started = self._clock()
        try:
            output = job.invoke(job.arguments)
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
