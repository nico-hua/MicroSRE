"""按轮调用模型，待本轮工具结果全部就绪后按请求顺序回填。"""

import time
from collections.abc import Callable, Sequence

from microsre.agent.messages import AgentResult, Message
from microsre.agent.stats import ExecutionStats
from microsre.context.budget import ContextBudget
from microsre.context.manager import ContextManager, ModelContext
from microsre.context.tokens import TokenEstimator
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
        context_budget: ContextBudget | None = None,
        tool_result_compression_threshold_tokens: int | None = None,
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
        self._token_estimator = token_estimator
        self._context_budget = context_budget
        threshold = tool_result_compression_threshold_tokens
        if threshold is not None and (type(threshold) is not int or threshold <= 0):
            raise ValueError("tool_result_compression_threshold_tokens 必须为正整数")
        self._compression_threshold = threshold
        self._registry = registry if registry is not None else ToolRegistry(tools or ())

    def run(self, question: str) -> AgentResult:
        """运行一次调查，最后一轮也完整回填所有工具结果。"""
        started = self._clock()
        stats = ExecutionStats()
        registry = self._registry.for_run(stats, clock=self._clock)
        stats.compression_enabled = (
            self._compression_threshold is not None and registry.evidence_store is not None
        )
        manager = ContextManager(
            self._token_estimator,
            self._context_budget,
            tool_result_compression_threshold_tokens=self._compression_threshold,
            evidence_store=registry.evidence_store,
        )
        messages: list[Message] = []
        if self._system_prompt is not None:
            messages.append(Message(role="system", content=self._system_prompt))
        messages.append(Message(role="user", content=question))

        final_answer = None
        for _ in range(self._max_steps):
            # 每轮只构建一次。末轮回填后不再发送的工具结果不会进入估算。
            context = manager.build(messages, registry.get_definitions())
            stats.context_rounds.append(context.stats)
            stats.model_call_count += 1
            assistant = self._request_model(context, stats)
            if assistant.role != "assistant":
                raise ValueError("模型必须返回 assistant 消息")
            messages.append(assistant)
            stats.record_usage(assistant.usage)
            if not assistant.tool_calls:
                final_answer = assistant.content
                break

            results = registry.execute_batch(assistant.tool_calls)
            # 工作线程全部返回后才编号。调用标识只在本批唯一，跨轮不能复用映射。
            for call, result in zip(assistant.tool_calls, results, strict=True):
                if result.tool_call_id != call.tool_call_id:
                    raise ValueError("工具结果与本轮请求不匹配")
                if registry.evidence_store is not None and result.status == "success":
                    entry = registry.get(call.name)
                    if entry is not None and entry.provides_evidence:
                        result.evidence_id = registry.evidence_store.save(
                            tool_name=call.name,
                            tool_call_id=call.tool_call_id,
                            round_number=stats.model_call_count,
                            result=result.result,
                        )
                messages.append(Message(role="tool", tool_result=result))

        stats.elapsed_seconds = self._clock() - started
        investigation = AgentResult(
            final_answer=final_answer,
            messages=messages,
            model_call_count=stats.model_call_count,
            tool_call_count=stats.tool_call_count,
            stop_reason="final_answer" if final_answer is not None else "max_steps",
            stats=stats,
        )
        investigation._evidence_store = registry.evidence_store
        return investigation

    def _request_model(self, context: ModelContext, stats: ExecutionStats) -> Message:
        """仅重试本轮请求，不重复追加助手消息或执行上一轮工具。"""
        attempt = 0
        delay = 1.0
        while True:
            stats.model_request_count += 1
            if attempt:
                stats.retry_count += 1
            try:
                reply = self._llm.chat(context.messages, context.tools)
                context.stats.model_request_count = attempt + 1
                context.stats.retry_count = attempt
                if reply.usage is not None:
                    context.stats.usage = reply.usage.model_copy()
                return reply.model_copy(deep=True)
            except LLMError as exc:
                # 异常请求也可能消耗 Token，不能把未知用量当成零。
                stats.record_usage(None)
                if not exc.retryable or attempt >= self._max_retries:
                    raise
                self._sleep(delay)
                delay *= 2
                attempt += 1
