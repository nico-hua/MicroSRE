"""管理请求内的完整会话历史、证据及预算内的模型视图。"""

from collections.abc import Sequence
from copy import deepcopy
from dataclasses import dataclass

from microsre.agent.messages import TERMINAL_RECEIPTS, Message, TerminalAction, ToolResult
from microsre.agent.prompts import build_system_prompt
from microsre.config.agent import AgentConfig
from microsre.context.compactor import HistoryCompactor, summary_view
from microsre.context.compression import ToolResultCompressor
from microsre.context.tokens import (
    HeuristicTokenEstimator,
    TokenEstimator,
    estimate_message_tokens,
    estimate_tool_definitions,
)
from microsre.diagnosis.evidence import EvidenceStore
from microsre.llm.base import LLMClient
from microsre.session.session import Session
from microsre.tools.base import ToolDefinition
from microsre.tools.builtin.read_evidence import ReadEvidence


@dataclass(frozen=True, slots=True, repr=False)
class ModelContext:
    """与内部历史和工具缓存隔离的一轮模型输入。"""

    messages: list[Message]
    tools: list[ToolDefinition]


class ContextManager:
    """应用级实例只提供固定依赖，每次输入派生独立的会话工作副本。"""

    def __init__(
        self, *, config: AgentConfig, llm: LLMClient, token_estimator: TokenEstimator | None = None
    ) -> None:
        """保存依赖，未开始调查时不访问会话或模型。"""
        self.config = config
        self._llm = llm
        self._estimator = (
            token_estimator if token_estimator is not None else HeuristicTokenEstimator()
        )
        self._session: Session
        self.evidence_store: EvidenceStore
        self._system: Message
        self._compactor: HistoryCompactor
        self._compressor: ToolResultCompressor | None = None
        self._estimated_until = 0
        self._message_tokens = 0
        self._definitions: list[ToolDefinition] | None = None
        self._definition_tokens = 0

    def for_run(
        self, session: Session, question: str, tool_names: Sequence[str]
    ) -> "ContextManager":
        """保留原会话版本和消息位置，按实际可用工具生成临时系统消息。"""
        context = ContextManager(config=self.config, llm=self._llm, token_estimator=self._estimator)
        context._session = session.model_copy(deep=True)
        context._session.messages.append(Message(role="user", content=question))
        context._system = Message(
            role="system", content=build_system_prompt(self.config.max_steps, tool_names)
        )
        context.evidence_store = EvidenceStore(session.evidence)
        context._compactor = HistoryCompactor(
            llm=self._llm,
            token_estimator=self._estimator,
            config=self.config,
            evidence_store=context.evidence_store,
        )
        if context._session.summary is not None:
            context._compactor.restore(context._session.summary, session.summary_until)
        if ReadEvidence.name in tool_names:
            context._compressor = ToolResultCompressor(
                self.config.tool_result_compression_threshold_tokens,
                context.evidence_store,
                self._estimator,
            )
        return context

    def build(self, tool_definitions: Sequence[ToolDefinition]) -> ModelContext:
        """针对真实发送视图估算预算，摘要只替换临时视图中的早期历史。"""
        if self._definitions != tool_definitions:
            self._definitions = deepcopy(list(tool_definitions))
            self._definition_tokens = estimate_tool_definitions(tool_definitions, self._estimator)
        history = (self._system, *self._session.messages)
        compactor = self._compactor
        inputs = history
        if compactor.summary is not None:
            inputs = summary_view(history, compactor.summary, 1, compactor.summary_until)

        # 只有本类能追加完整批次。摘要更新会重算整个视图，其余轮次只计新增后缀。
        size = self._message_tokens + sum(
            estimate_message_tokens(inputs[self._estimated_until :], self._estimator)
        )
        if size + self._definition_tokens > self.config.context_budget.input_budget_tokens:
            inputs, size = compactor.compact(history, self._definition_tokens)
        self._message_tokens = size
        self._estimated_until = len(inputs)
        return ModelContext(deepcopy(list(inputs)), deepcopy(list(tool_definitions)))

    def append_assistant(self, message: Message) -> None:
        """独立文本消息不能留下未完成的工具请求。"""
        if message.role != "assistant" or message.tool_calls:
            raise ValueError("必须提供无工具请求的助手消息")
        self._session.messages.append(message.model_copy(deep=True))

    def append_tool_batch(
        self, assistant: Message, results: list[ToolResult], terminal_action: TerminalAction | None
    ) -> None:
        """先核对整批标识并构造全部回执，再一次性写入，避免半个调用批次。"""
        calls = assistant.tool_calls
        if (
            assistant.role != "assistant"
            or not calls
            or len(calls) != len(results)
            or any(call.tool_call_id != result.tool_call_id for call, result in zip(calls, results))
        ):
            raise ValueError("工具请求与结果不匹配")
        batch = [assistant.terminal_record(results) if terminal_action else assistant]
        for call, result in zip(calls, results, strict=True):
            if terminal_action is not None and result.status == "success":
                if len(calls) != 1 or call.name != terminal_action:
                    raise ValueError("终止工具必须单独调用")
                result = result.model_copy(update={"result": TERMINAL_RECEIPTS[terminal_action]})
            elif self._compressor and result.evidence_id:
                result = self._compressor.compress(call.name, result)
            batch.append(Message(role="tool", tool_result=result))
        self._session.messages.extend(deepcopy(batch))

    def to_session(self) -> Session:
        """保留创建时间和读取时的版本指纹，只导出完整交互、有效摘要和独立证据。"""
        session = self._session.model_copy(deep=True)
        session.summary = deepcopy(self._compactor.summary)
        session.summary_until = self._compactor.summary_until
        session.evidence = self.evidence_store.export()
        return session
