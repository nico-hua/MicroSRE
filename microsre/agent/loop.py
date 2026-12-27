"""按轮调用模型，待本轮工具结果全部就绪后按请求顺序回填。"""

import time
from collections.abc import Callable, Sequence
from copy import deepcopy

from microsre.agent.messages import AgentResult, Message
from microsre.agent.stats import ExecutionStats
from microsre.context.stats import estimate_context
from microsre.context.tokens import HeuristicTokenEstimator, TokenEstimator
from microsre.llm.base import LLMClient
from microsre.llm.exceptions import LLMError
from microsre.tools.base import Tool
from microsre.tools.registry import ToolRegistry


class AgentLoop:
    """协调模型请求、工具调用和消息回填，按轮推进调查。"""

    def __init__(
        self,
        llm: LLMClient,
        tools: Sequence[Tool] | None = None,
        *,
        registry: ToolRegistry | None = None,
        max_steps: int = 10,
        max_retries: int = 2,
        system_prompt: str | None = None,
        token_estimator: TokenEstimator | None = None,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        """注入工具序列或已装配的注册器，时钟和等待函数均以秒为单位。"""
        if registry is not None and tools is not None:
            raise ValueError("不能同时指定 tools 和 registry")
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
        self._token_estimator = (
            token_estimator if token_estimator is not None else HeuristicTokenEstimator()
        )
        self._registry = registry if registry is not None else ToolRegistry(tools or ())

    def run(self, question: str) -> AgentResult:
        """运行一次调查，最后一轮也完整回填所有工具结果。"""
        started = self._clock()
        stats = ExecutionStats()
        registry = self._registry.for_run(stats, clock=self._clock)
        messages: list[Message] = []
        if self._system_prompt is not None:
            messages.append(Message(role="system", content=self._system_prompt))
        messages.append(Message(role="user", content=question))

        final_answer = None
        for _ in range(self._max_steps):
            stats.model_call_count += 1
            assistant = self._request_model(messages, stats, registry)
            if assistant.role != "assistant":
                raise ValueError("模型必须返回 assistant 消息")
            messages.append(assistant)
            stats.record_usage(assistant.usage)
            if not assistant.tool_calls:
                final_answer = assistant.content
                break

            for result in registry.execute_batch(assistant.tool_calls):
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

    def _request_model(
        self, messages: list[Message], stats: ExecutionStats, registry: ToolRegistry
    ) -> Message:
        """仅重试本轮请求，不重复追加助手消息或执行上一轮工具。"""
        attempt = 0
        delay = 1.0
        while True:
            # 每次尝试使用独立副本，避免客户端修改历史或后续请求中的工具定义。
            history = deepcopy(messages)
            definitions = registry.get_definitions()
            if attempt == 0:
                # 在发送前取样。未进入下一轮的末尾工具结果不属于已发送上下文。
                previous = stats.context_rounds[-1] if stats.context_rounds else None
                context = estimate_context(history, definitions, self._token_estimator, previous)
                stats.context_rounds.append(context)

            stats.model_request_count += 1
            if attempt:
                stats.retry_count += 1
            try:
                reply = self._llm.chat(history, definitions)
                context.model_request_count = attempt + 1
                context.retry_count = attempt
                if reply.usage is not None:
                    context.usage = reply.usage.model_copy()
                return reply.model_copy(deep=True)
            except LLMError as exc:
                # 异常请求也可能消耗 Token，不能把未知用量当成零。
                stats.record_usage(None)
                if not exc.retryable or attempt >= self._max_retries:
                    raise
                self._sleep(delay)
                delay *= 2
                attempt += 1
