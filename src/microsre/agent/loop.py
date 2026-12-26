"""按执行预算串行调度同步模型和本地工具。"""

import json
import time
from collections.abc import Callable, Sequence
from copy import deepcopy

from pydantic import ValidationError

from microsre.agent.budget import ExecutionBudget, ExecutionLimits
from microsre.agent.messages import AgentResult, Message, ToolCall, ToolErrorCode, ToolResult
from microsre.llm.base import LLMClient
from microsre.llm.exceptions import LLMError
from microsre.tools.base import TimeoutAwareTool, Tool, ToolDefinition


class AgentLoop:
    """复用模型和工具，每次调查单独管理执行预算和历史。"""

    def __init__(
        self,
        llm: LLMClient,
        tools: Sequence[Tool] = (),
        *,
        max_steps: int | None = None,
        system_prompt: str | None = None,
        limits: ExecutionLimits | None = None,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        """保留原有 max_steps 覆盖方式，时钟和等待函数均以秒为单位。"""
        self._limits = limits or ExecutionLimits()
        if max_steps is not None:
            self._limits = ExecutionLimits.model_validate(
                self._limits.model_dump() | {"max_steps": max_steps}
            )
        self._llm = llm
        self._clock = clock
        self._sleep = sleep
        self._system_prompt = system_prompt
        self._tools: dict[str, Tool] = {}
        for tool in tools:
            if tool.name in self._tools:
                raise ValueError(f"工具名称重复：{tool.name}")
            self._tools[tool.name] = tool

        # 模型只看到描述和参数约束，执行权限留在本地。
        self._definitions = tuple(
            ToolDefinition(
                name=tool.name,
                description=tool.description,
                parameters=tool.parameters.model_json_schema() | {"additionalProperties": False},
            )
            for tool in self._tools.values()
        )

    def run(self, question: str) -> AgentResult:
        """运行一次调查。停止调度后仍为本轮的所有工具请求保留配对结果。"""
        budget = ExecutionBudget(self._limits, self._clock)
        stats = budget.stats
        messages: list[Message] = []
        if self._system_prompt is not None:
            messages.append(Message(role="system", content=self._system_prompt))
        messages.append(Message(role="user", content=question))

        final_answer = None
        while True:
            reason = budget.exhausted()
            if reason is not None:
                break
            if stats.model_call_count >= self._limits.max_steps:
                reason = "max_steps"
                break

            assistant = self._request_model(messages, budget)
            if assistant is None:
                reason = "timeout"
                break
            if assistant.role != "assistant":
                raise ValueError("模型必须返回 assistant 消息")
            messages.append(assistant)
            stats.record_usage(assistant.usage)
            if not assistant.tool_calls:
                # Token 数在响应后才可知，达到阈值不丢弃按时收到的有效答案。
                if budget.remaining_seconds() <= 0:
                    reason = "timeout"
                else:
                    reason = "final_answer"
                    final_answer = assistant.content
                break

            for call in assistant.tool_calls:
                # 先检查已消耗的额度，再计入本次请求，包括被拒绝的超额请求。
                blocked = budget.exhausted()
                stats.tool_call_count += 1
                if blocked is not None:
                    result = _failure(call, "budget_exceeded", "调查预算已耗尽，未执行工具")
                else:
                    result = self._execute_tool(call, budget)
                messages.append(Message(role="tool", tool_result=result))

        stats.elapsed_seconds = self._clock() - budget.started_at
        return AgentResult(
            final_answer=final_answer,
            messages=messages,
            model_call_count=stats.model_call_count,
            tool_call_count=stats.tool_call_count,
            stop_reason=reason,
            stats=stats,
        )

    def _request_model(self, messages: list[Message], budget: ExecutionBudget) -> Message | None:
        """只重试当前轮的模型请求。超时返回空值，永久错误或重试耗尽时向上抛出。"""
        stats = budget.stats
        delay = 1.0
        attempt = 0
        while True:
            # 独立副本避免客户端修改历史而影响后续重试或其他调查。
            history = deepcopy(messages)
            definitions = deepcopy(self._definitions)
            remaining = budget.remaining_seconds()
            if remaining <= 0:
                return None
            if attempt == 0:
                stats.model_call_count += 1
            else:
                stats.retry_count += 1
            stats.model_request_count += 1
            try:
                reply = self._llm.chat(history, definitions, timeout_seconds=remaining)
                return reply.model_copy(deep=True)
            except LLMError as exc:
                # 异常请求不一定没有消耗 Token，不能将未知用量当成零。
                stats.record_usage(None)
                if not exc.retryable:
                    raise
                remaining = budget.remaining_seconds()
                if remaining <= 0:
                    return None
                if attempt >= self._limits.max_retries:
                    raise
                self._sleep(min(delay, remaining))
                delay *= 2
                attempt += 1

    def _execute_tool(self, call: ToolCall, budget: ExecutionBudget) -> ToolResult:
        """查找工具，隔离参数模型和工具实现自身的故障。"""
        tool = self._tools.get(call.name)
        if tool is None:
            return _failure(call, "unknown_tool", f"未找到工具 {call.name}")
        try:
            return _invoke_tool(tool, call, budget)
        except Exception as exc:
            # 单个工具故障不能中断整批调用，避免回显原始异常中的敏感值。
            return _failure(call, "execution_error", f"工具执行失败（{type(exc).__name__}）")


def _failure(call: ToolCall, code: ToolErrorCode, message: str) -> ToolResult:
    """为未执行和执行失败的请求统一保留原始调用标识。"""
    return ToolResult(
        tool_call_id=call.tool_call_id, status="error", error_code=code, error=message
    )


def _invoke_tool(tool: Tool, call: ToolCall, budget: ExecutionBudget) -> ToolResult:
    """先校验并补齐默认值，再判重和执行；同步工具返回后复核时间。"""
    try:
        params = tool.parameters.model_validate(
            deepcopy(call.arguments), strict=True, extra="forbid"
        )
    except ValidationError as exc:
        issues = [
            f"{'.'.join(map(str, issue['loc'])) or 'arguments'} ({issue['type']})"
            for issue in exc.errors(include_input=False)
        ]
        return _failure(call, "invalid_arguments", "参数错误：" + "、".join(issues))

    arguments = params.model_dump()
    normalized = json.dumps(params.model_dump(mode="json"), sort_keys=True)
    started = budget.clock()
    timeout = min(budget.limits.tool_timeout_seconds, budget.deadline - started)
    if timeout <= 0:
        return _failure(call, "budget_exceeded", "调查已超时，未执行工具")
    if not budget.allow_execution(call.name, normalized):
        return _failure(call, "duplicate_call", "相同工具和参数已连续执行三次，请调整查询条件")

    try:
        if isinstance(tool, TimeoutAwareTool):
            output = tool.execute_with_timeout(arguments, timeout_seconds=timeout)
        else:
            output = tool.execute(arguments)
    except Exception as exc:
        # 工具可能在时限过后才抛出普通 I/O 错误，和迟到的成功结果一样按超时处理。
        if not isinstance(exc, TimeoutError) and budget.clock() - started < timeout:
            raise
        return _failure(call, "tool_timeout", "工具执行超时")
    # 不借助后台线程强行终止同步函数，迟到的数据不会作为有效证据交给模型。
    if budget.clock() - started >= timeout:
        return _failure(call, "tool_timeout", "工具执行超时")
    return ToolResult(tool_call_id=call.tool_call_id, status="success", result=output)
