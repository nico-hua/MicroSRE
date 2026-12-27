"""接收用户问题，为单次调查组装依赖并记录总耗时。"""

import time
from collections.abc import Callable, Sequence

from microsre.agent.messages import AgentResult
from microsre.agent.runner import AgentRunner, AgentRunSpec
from microsre.agent.stats import ExecutionStats
from microsre.context.budget import ContextBudget
from microsre.context.manager import ContextManager
from microsre.context.tokens import TokenEstimator
from microsre.llm.base import LLMClient
from microsre.tools.base import Tool
from microsre.tools.registry import ToolRegistry


class AgentLoop:
    """管理调查生命周期，可复用客户端和工具，隔离每次运行的状态。"""

    def __init__(
        self,
        llm: LLMClient,
        tools: Sequence[Tool] | None = None,
        *,
        registry: ToolRegistry | None = None,
        runner: AgentRunner | None = None,
        max_steps: int = 10,
        max_retries: int | None = None,
        system_prompt: str | None = None,
        token_estimator: TokenEstimator | None = None,
        context_budget: ContextBudget | None = None,
        tool_result_compression_threshold_tokens: int | None = None,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] | None = None,
    ) -> None:
        """注入工具序列或注册器。旧调用方可显式覆盖客户端的重试设置。"""
        if registry is not None and tools is not None:
            raise ValueError("不能同时指定 tools 和 registry")
        if isinstance(max_steps, bool) or not isinstance(max_steps, int) or max_steps < 1:
            raise ValueError("max_steps 必须为正整数")
        if max_retries is not None or sleep is not None:
            llm = llm.with_retry_options(max_retries=max_retries, sleep=sleep)
        self._max_steps = max_steps
        self._runner = runner if runner is not None else AgentRunner()
        self._llm = llm
        self._clock = clock
        self._system_prompt = system_prompt
        self._token_estimator = token_estimator
        self._context_budget = context_budget
        threshold = tool_result_compression_threshold_tokens
        if threshold is not None and (type(threshold) is not int or threshold <= 0):
            raise ValueError("tool_result_compression_threshold_tokens 必须为正整数")
        self._compression_threshold = threshold
        self._registry = registry if registry is not None else ToolRegistry(tools or ())

    def run(self, question: str) -> AgentResult:
        """创建调查状态并交给执行器，耗时覆盖初始化、模型请求和所有工具调用。"""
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
        spec = AgentRunSpec(
            messages=manager.build_initial_messages(question, self._system_prompt),
            llm=self._llm,
            registry=registry,
            context_manager=manager,
            max_steps=self._max_steps,
            stats=stats,
        )
        result = self._runner.run(spec)
        result.stats.elapsed_seconds = self._clock() - started
        return result
