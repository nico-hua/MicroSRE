"""统一管理工具注册、定义查询与同步执行。"""

import json
import time
from collections.abc import Callable, Iterable
from copy import deepcopy
from dataclasses import dataclass, field
from functools import partial
from typing import Any

from jsonschema.protocols import Validator
from pydantic import BaseModel, JsonValue, ValidationError

from microsre.agent.messages import ToolCall, ToolErrorCode, ToolResult
from microsre.agent.stats import ExecutionStats
from microsre.tools.base import (
    TimeoutAwareTool,
    Tool,
    ToolArgumentError,
    ToolDefinition,
    describe_tool,
    resolve_tool_timeout,
    validate_tool_name,
)
from microsre.tools.schema import compile_schema


@dataclass(frozen=True, slots=True)
class RegisteredTool:
    """复用注册时确定的工具、超时、模型定义和参数校验器。"""

    tool: Tool = field(repr=False)
    timeout_seconds: float
    _definition: ToolDefinition = field(repr=False)
    _validator: type[BaseModel] | Validator = field(repr=False)

    @property
    def definition(self) -> ToolDefinition:
        """按需复制嵌套的参数 Schema，单纯查找工具时无需复制。"""
        return deepcopy(self._definition)


class ToolRegistry:
    """按名称注册和执行工具，可为不同调查复用已校验的注册记录。"""

    def __init__(
        self,
        tools: Iterable[Tool] = (),
        *,
        stats: ExecutionStats | None = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        """按输入顺序注册，直接调用 execute 时使用本实例的统计和单调时钟。"""
        self._entries: dict[str, RegisteredTool] = {}
        self._stats = stats if stats is not None else ExecutionStats()
        self._clock = clock
        self._last_signature: tuple[str, str] | None = None
        self._consecutive_count = 0
        for tool in tools:
            self.register(tool)

    def for_run(
        self, stats: ExecutionStats, *, clock: Callable[[], float] = time.monotonic
    ) -> "ToolRegistry":
        """为本次调查隔离判重、统计和时钟，同时保留工具实例与已缓存的定义。"""
        registry = ToolRegistry(stats=stats, clock=clock)
        # 只复制名称映射，确保本次模型看到的工具和可执行的工具始终一致。
        registry._entries = self._entries.copy()
        return registry

    def register(self, tool: Tool) -> None:
        """校验名称、超时和参数定义，全部成功后才写入记录。"""
        name = tool.name
        validate_tool_name(name)
        if name in self._entries:
            raise ValueError(f"工具名称重复：{name}")

        timeout = resolve_tool_timeout(tool)
        definition = describe_tool(tool)
        parameters = tool.parameters
        self._entries[name] = RegisteredTool(
            tool=tool,
            timeout_seconds=timeout,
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

    def execute(self, call: ToolCall) -> ToolResult:
        """处理单个请求，未知工具也会计数并按原调用标识返回错误。"""
        self._stats.tool_call_count += 1
        entry = self.get(call.name)
        if entry is None:
            return _failure(call, "unknown_tool", f"未找到工具 {call.name}")

        try:
            return self._execute_registered(call, entry)
        except Exception as exc:
            # 隔离工具和自定义校验器的内部故障，只反馈异常类型，用户中断继续向上传递。
            return _failure(call, "execution_error", f"工具执行失败（{type(exc).__name__}）")

    def _execute_registered(self, call: ToolCall, entry: RegisteredTool) -> ToolResult:
        """按注册时的约束校验参数，对实际要执行的内容判重。"""
        # 校验器和工具可能修改嵌套参数，消息历史必须保留原始请求。
        arguments = deepcopy(call.arguments)
        validator = entry._validator
        if isinstance(validator, type):
            try:
                params = validator.model_validate(arguments, strict=True, extra="forbid")
            except ValidationError as exc:
                issues = [
                    f"{'.'.join(map(str, issue['loc'])) or 'arguments'} ({issue['type']})"
                    for issue in exc.errors(include_input=False, include_context=False)
                ]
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
        if self._is_duplicate(call.name, signature):
            return _failure(call, "duplicate_call", "相同工具和参数已连续执行三次，请调整查询条件")

        try:
            output = self._invoke(entry, arguments)
        except ToolArgumentError:
            return _failure(call, "invalid_arguments", "工具拒绝了调用参数")
        except TimeoutError:
            return _failure(call, "tool_timeout", "工具执行超时")
        return ToolResult(tool_call_id=call.tool_call_id, status="success", result=output)

    def _is_duplicate(self, name: str, normalized_json: str) -> bool:
        """按键排序后判重，拒绝第四次及以后连续重复的请求。"""
        signature = (name, normalized_json)
        if signature != self._last_signature:
            self._last_signature = signature
            self._consecutive_count = 0
        self._consecutive_count += 1
        return self._consecutive_count > 3

    def _invoke(self, entry: RegisteredTool, arguments: dict[str, Any]) -> JsonValue:
        """仅计量工具执行阶段，达到注册时限后丢弃迟到的结果。"""
        tool = entry.tool
        timeout = entry.timeout_seconds
        invoke: Callable[[dict[str, Any]], JsonValue]
        if isinstance(tool, TimeoutAwareTool):
            invoke = partial(tool.execute_with_timeout, timeout_seconds=timeout)
        else:
            invoke = tool.execute

        started = self._clock()
        self._stats.tool_execution_count += 1
        try:
            output = invoke(arguments)
        except Exception as exc:
            # 超过时限才报告的普通 I/O 故障也按超时处理。
            if self._clock() - started >= timeout:
                raise TimeoutError from exc
            raise
        # 同步函数只有交还控制权后才能复核耗时。
        if self._clock() - started >= timeout:
            raise TimeoutError
        return output


def _failure(call: ToolCall, code: ToolErrorCode, message: str) -> ToolResult:
    """为未执行和执行失败的请求统一保留原始调用标识。"""
    return ToolResult(
        tool_call_id=call.tool_call_id, status="error", error_code=code, error=message
    )
