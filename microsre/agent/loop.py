"""按模型轮数串行调度同步模型和本地工具。"""

import time
from collections.abc import Callable, Sequence
from copy import deepcopy

from pydantic import ValidationError

from microsre.agent.messages import AgentResult, Message, ToolCall, ToolErrorCode, ToolResult
from microsre.agent.stats import ConsecutiveCalls, ExecutionStats
from microsre.llm.base import LLMClient
from microsre.llm.exceptions import LLMError
from microsre.tools.base import Tool, describe_tool, execute_tool, resolve_tool_timeout


class AgentLoop:
    """复用模型和工具，每次调查独立管理消息、统计和连续调用记录。"""

    def __init__(
        self,
        llm: LLMClient,
        tools: Sequence[Tool] = (),
        *,
        max_steps: int = 10,
        max_retries: int = 2,
        system_prompt: str | None = None,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        """设定模型轮数和每轮额外重试次数，时钟和等待函数均以秒为单位。"""
        if isinstance(max_steps, bool) or not isinstance(max_steps, int) or max_steps < 1:
            raise ValueError("max_steps 必须为正整数")
        if isinstance(max_retries, bool) or not isinstance(max_retries, int) or max_retries < 0:
            raise ValueError("max_retries 必须为非负整数")
        self._max_steps = max_steps
        self._max_retries = max_retries
        self._llm = llm
        self._clock = clock
        self._sleep = sleep
        self._system_prompt = system_prompt
        self._tools: dict[str, tuple[Tool, float]] = {}
        for tool in tools:
            if tool.name in self._tools:
                raise ValueError(f"工具名称重复：{tool.name}")
            self._tools[tool.name] = (tool, resolve_tool_timeout(tool))

        # 仅向模型提供工具描述和业务参数，执行时限保存在本地。
        self._definitions = tuple(describe_tool(tool) for tool in tools)

    def run(self, question: str) -> AgentResult:
        """运行一次调查，最后一轮也完整回填所有工具结果。"""
        started = self._clock()
        stats = ExecutionStats()
        consecutive = ConsecutiveCalls()
        messages: list[Message] = []
        if self._system_prompt is not None:
            messages.append(Message(role="system", content=self._system_prompt))
        messages.append(Message(role="user", content=question))

        final_answer = None
        for _ in range(self._max_steps):
            stats.model_call_count += 1
            assistant = self._request_model(messages, stats)
            if assistant.role != "assistant":
                raise ValueError("模型必须返回 assistant 消息")
            messages.append(assistant)
            stats.record_usage(assistant.usage)
            if not assistant.tool_calls:
                final_answer = assistant.content
                break

            for call in assistant.tool_calls:
                stats.tool_call_count += 1
                try:
                    result = self._execute_tool(call, stats, consecutive)
                except Exception as exc:
                    # 隔离工具及其校验器的故障，不把原始异常中的敏感值交给模型。
                    result = _failure(
                        call, "execution_error", f"工具执行失败（{type(exc).__name__}）"
                    )
                messages.append(Message(role="tool", tool_result=result))

        stats.elapsed_seconds = self._clock() - started
        return AgentResult(
            final_answer=final_answer,
            messages=messages,
            model_call_count=stats.model_call_count,
            tool_call_count=stats.tool_call_count,
            stop_reason="final_answer" if final_answer is not None else "max_steps",
            stats=stats,
        )

    def _request_model(self, messages: list[Message], stats: ExecutionStats) -> Message:
        """仅重试本轮请求，不重复追加助手消息或执行上一轮工具。"""
        attempt = 0
        delay = 1.0
        while True:
            # 每次尝试使用独立副本，避免客户端修改历史或后续请求中的工具定义。
            history = deepcopy(messages)
            definitions = deepcopy(self._definitions)
            stats.model_request_count += 1
            if attempt:
                stats.retry_count += 1
            try:
                reply = self._llm.chat(history, definitions)
                return reply.model_copy(deep=True)
            except LLMError as exc:
                # 异常请求也可能消耗 Token，不能把未知用量当成零。
                stats.record_usage(None)
                if not exc.retryable or attempt >= self._max_retries:
                    raise
                self._sleep(delay)
                delay *= 2
                attempt += 1

    def _execute_tool(
        self, call: ToolCall, stats: ExecutionStats, consecutive: ConsecutiveCalls
    ) -> ToolResult:
        """校验并补齐参数后判重，只在进入工具实现时增加执行次数。"""
        entry = self._tools.get(call.name)
        if entry is None:
            return _failure(call, "unknown_tool", f"未找到工具 {call.name}")
        tool, timeout = entry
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
        if consecutive.is_duplicate(call.name, params):
            return _failure(call, "duplicate_call", "相同工具和参数已连续执行三次，请调整查询条件")

        stats.tool_execution_count += 1
        try:
            output = execute_tool(tool, arguments, timeout, self._clock)
        except TimeoutError:
            return _failure(call, "tool_timeout", "工具执行超时")
        return ToolResult(tool_call_id=call.tool_call_id, status="success", result=output)


def _failure(call: ToolCall, code: ToolErrorCode, message: str) -> ToolResult:
    """为未执行和执行失败的请求统一保留原始调用标识。"""
    return ToolResult(
        tool_call_id=call.tool_call_id, status="error", error_code=code, error=message
    )
