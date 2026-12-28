"""组装预算内的模型输入，所有会话数据由本次调用提供。"""

from collections.abc import Sequence
from copy import deepcopy
from dataclasses import dataclass

from microsre.agent.messages import Message
from microsre.agent.prompts import build_system_prompt
from microsre.config.agent import AgentConfig
from microsre.context.compactor import HistoryCompactor, InvestigationSummary, summary_view
from microsre.context.tokens import (
    TokenEstimator,
    estimate_message_tokens,
    estimate_tool_definitions,
)
from microsre.tools.base import ToolDefinition


@dataclass(frozen=True, slots=True, repr=False)
class ModelContext:
    """本轮独立的模型输入及供后续轮次延续的摘要。"""

    messages: list[Message]
    tools: list[ToolDefinition]
    summary: InvestigationSummary | None
    summary_until: int


@dataclass(slots=True, repr=False)
class EstimateCache:
    """一次执行内已估算的输入前缀。只与独立副本比较，防止嵌套字段变化后误用。"""

    messages: tuple[Message, ...] = ()
    message_tokens: int = 0
    tools: tuple[ToolDefinition, ...] = ()
    definition_tokens: int = 0


class ContextManager:
    """复用预算配置、估算器和历史压缩器，不持有会话或具体请求的历史。"""

    def __init__(
        self, *, config: AgentConfig, token_estimator: TokenEstimator, compactor: HistoryCompactor
    ) -> None:
        """应用启动时接收固定依赖。"""
        self._budget = config.context_budget
        self._estimator = token_estimator
        self._compactor = compactor

    def build(
        self,
        *,
        history: Sequence[Message],
        new_messages: Sequence[Message],
        tools: Sequence[ToolDefinition],
        summary: InvestigationSummary | None,
        summary_until: int,
        evidence_ids: set[str],
        max_steps: int,
        cache: EstimateCache | None = None,
    ) -> ModelContext:
        """按持久化消息的绝对位置替换已覆盖历史，严格超预算才增量摘要。"""
        system = Message(
            role="system", content=build_system_prompt(max_steps, [tool["name"] for tool in tools])
        )
        complete = (system, *history, *new_messages)
        inputs = complete if summary is None else summary_view(complete, summary, 1, summary_until)
        if cache is None:
            cache = EstimateCache()
        definitions = tuple(tools)
        if cache.tools != definitions:
            cache.definition_tokens = estimate_tool_definitions(tools, self._estimator)
            cache.tools = deepcopy(definitions)

        # 历史、摘要或系统提示词被替换时，旧前缀不再适用。正常追加只估算新批次。
        prefix = cache.messages
        if inputs[: len(prefix)] != prefix:
            prefix = ()
        size = cache.message_tokens if prefix else 0
        size += sum(estimate_message_tokens(inputs[len(prefix) :], self._estimator))
        if size + cache.definition_tokens > self._budget.input_budget_tokens:
            compacted = self._compactor.compact(
                history=complete,
                definition_tokens=cache.definition_tokens,
                summary=summary,
                summary_until=summary_until,
                evidence_ids=evidence_ids,
            )
            inputs, size = compacted.messages, compacted.message_tokens
            summary, summary_until = compacted.summary, compacted.summary_until
            prefix = ()
        cache.messages = prefix + deepcopy(inputs[len(prefix) :])
        cache.message_tokens = size
        return ModelContext(
            messages=deepcopy(list(inputs)),
            tools=deepcopy(list(tools)),
            summary=deepcopy(summary),
            summary_until=summary_until,
        )
