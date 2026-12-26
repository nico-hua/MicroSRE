"""单次调查内的同步工具执行、连续调用检测和错误处理。"""

import json
import time
from collections.abc import Callable
from copy import deepcopy
from functools import partial
from typing import Any

from pydantic import BaseModel, JsonValue, ValidationError

from microsre.agent.messages import ToolCall, ToolErrorCode, ToolResult
from microsre.agent.stats import ExecutionStats
from microsre.tools.base import TimeoutAwareTool
from microsre.tools.registry import RegisteredTool, ToolRegistry


class ConsecutiveCalls:
    """单次调查内连续执行的同名同参工具记录。"""

    def __init__(self) -> None:
        """每次调查独立计数，不保存完整工具调用历史。"""
        self._last: tuple[str, str] | None = None
        self._count = 0

    def is_duplicate(self, name: str, params: BaseModel) -> bool:
        """按补齐默认值后的参数判重，拒绝第四次及以后连续重复的请求。"""
        signature = (name, json.dumps(params.model_dump(mode="json"), sort_keys=True))
        if signature != self._last:
            self._last = signature
            self._count = 0
        self._count += 1
        return self._count > 3


class ToolExecutor:
    """在一次调查内逐个执行工具，跨模型轮次复用判重记录和统计。"""

    def __init__(
        self,
        registry: ToolRegistry,
        stats: ExecutionStats,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        """复用已注册的工具，使用本次调查的统计对象和以秒为单位的单调时钟。"""
        self._registry = registry
        self._stats = stats
        self._clock = clock
        self._consecutive = ConsecutiveCalls()

    def execute(self, call: ToolCall) -> ToolResult:
        """处理一条工具请求，成功和失败都保留原始调用标识。"""
        self._stats.tool_call_count += 1
        entry = self._registry.get(call.name)
        if entry is None:
            return _failure(call, "unknown_tool", f"未找到工具 {call.name}")

        try:
            return self._execute_registered(call, entry)
        except Exception as exc:
            # 隔离工具和自定义校验器的内部故障，只反馈异常类型，用户中断继续向上传递。
            return _failure(call, "execution_error", f"工具执行失败（{type(exc).__name__}）")

    def _execute_registered(self, call: ToolCall, entry: RegisteredTool) -> ToolResult:
        """严格校验参数，按补齐默认值后的内容判重，再执行工具。"""
        try:
            # 校验器可能原地修改嵌套参数，消息历史必须保留模型的原始请求。
            params = entry.tool.parameters.model_validate(
                deepcopy(call.arguments), strict=True, extra="forbid"
            )
        except ValidationError as exc:
            issues = [
                f"{'.'.join(map(str, issue['loc'])) or 'arguments'} ({issue['type']})"
                for issue in exc.errors(include_input=False, include_context=False)
            ]
            return _failure(call, "invalid_arguments", "参数错误：" + "、".join(issues))

        arguments = params.model_dump()
        if self._consecutive.is_duplicate(call.name, params):
            return _failure(call, "duplicate_call", "相同工具和参数已连续执行三次，请调整查询条件")

        try:
            output = self._invoke(entry, arguments)
        except TimeoutError:
            return _failure(call, "tool_timeout", "工具执行超时")
        return ToolResult(tool_call_id=call.tool_call_id, status="success", result=output)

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
