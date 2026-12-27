"""为一次调查准备逐轮模型输入，在同轮重试间复用未被客户端修改的快照。"""

from collections.abc import Sequence
from copy import deepcopy
from dataclasses import dataclass, field

from pydantic import BaseModel

from microsre.agent.messages import Message, ToolCall, ToolResult
from microsre.agent.stats import ContextRound
from microsre.context.budget import ContextBudget
from microsre.context.compactor import HistoryCompactor
from microsre.context.compression import ToolResultCompressor
from microsre.context.stats import estimate_context, estimate_tool_tokens
from microsre.context.tokens import HeuristicTokenEstimator, TokenEstimator
from microsre.diagnosis.evidence import EvidenceStore
from microsre.tools.base import ToolDefinition


@dataclass(frozen=True, slots=True)
class ModelContext:
    """一轮的输入快照和统计。每次读取消息或工具都返回独立的请求副本。"""

    _messages: tuple[Message, ...] = field(repr=False)
    _tools: tuple[ToolDefinition, ...] = field(repr=False)
    stats: ContextRound

    @property
    def messages(self) -> list[Message]:
        """隔离模型客户端可能改写的消息、参数和工具结果。"""
        return deepcopy(list(self._messages))

    @property
    def tools(self) -> list[ToolDefinition]:
        """即使客户端修改嵌套 Schema，重试仍能取得原定义。"""
        return deepcopy(list(self._tools))


def _same_input(left: object, right: object) -> bool:
    """按协议内容比较快照，不重复序列化已估算的历史。"""
    if left is right:
        return True
    if type(left) is not type(right):
        # Python 的 True、1 和 1.0 相等，但在请求中的写法不同。
        return False
    if isinstance(left, BaseModel):
        return _same_input(vars(left), vars(right))
    if isinstance(left, dict) and isinstance(right, dict):
        # 参数编码保留键顺序，顺序变化也可能改变分词结果。
        return len(left) == len(right) and all(
            key == other_key and _same_input(value, other_value)
            for (key, value), (other_key, other_value) in zip(left.items(), right.items())
        )
    if isinstance(left, (list, tuple)) and isinstance(right, (list, tuple)):
        return len(left) == len(right) and all(_same_input(a, b) for a, b in zip(left, right))
    if isinstance(left, float):
        return repr(left) == repr(right)
    return left == right


class ContextManager:
    """按调查隔离历史快照、估算缓存和可选的单轮输入预算。"""

    def __init__(
        self,
        token_estimator: TokenEstimator | None = None,
        budget: ContextBudget | None = None,
        *,
        tool_result_compression_threshold_tokens: int | None = None,
        evidence_store: EvidenceStore | None = None,
        history_compactor: HistoryCompactor | None = None,
    ) -> None:
        """使用调用方提供的估算器，未指定预算时只统计输入组成。"""
        if history_compactor is not None:
            if budget is not None and budget != history_compactor.budget:
                raise ValueError("历史压缩与上下文必须使用相同预算")
            budget = history_compactor.budget
            if token_estimator is None:
                token_estimator = history_compactor.token_estimator
        self._estimator = (
            token_estimator if token_estimator is not None else HeuristicTokenEstimator()
        )
        self._budget = budget
        self._compressor = None
        if evidence_store is not None and tool_result_compression_threshold_tokens is not None:
            self._compressor = ToolResultCompressor(
                tool_result_compression_threshold_tokens, evidence_store, self._estimator
            )
        self._compactor = history_compactor
        self._compression_sizes: dict[str, tuple[int, int]] = {}
        self._history: tuple[Message, ...] = ()
        self._previous: ModelContext | None = None
        self._round_number = 0

    @staticmethod
    def build_initial_messages(question: str, system_prompt: str | None = None) -> list[Message]:
        """组装本次调查的原始历史。首轮估算留到取得工具定义后统一进行。"""
        messages = []
        if system_prompt is not None:
            messages.append(Message(role="system", content=system_prompt))
        messages.append(Message(role="user", content=question))
        return messages

    def build_tool_messages(
        self, calls: Sequence[ToolCall], results: Sequence[ToolResult]
    ) -> list[Message]:
        """证据已经保存，按请求顺序一次性生成调查历史中的工具消息。"""
        messages = []
        for call, result in zip(calls, results, strict=True):
            if call.tool_call_id != result.tool_call_id:
                raise ValueError("工具结果与调用标识不匹配")
            evidence_id = result.evidence_id
            if self._compressor is not None and evidence_id and result.status == "success":
                before = estimate_tool_tokens(result, self._estimator)
                if before > self._compressor.threshold_tokens:
                    result, after = self._compressor.compress(
                        call.name, result, original_tokens=before
                    )
                    if after < before:
                        self._compression_sizes[evidence_id] = (before, after)
            messages.append(Message(role="tool", tool_result=result))
        return messages

    def invalidate_cache(self) -> None:
        """要求下轮全量重估，保留逻辑轮次及用于校验摘要覆盖范围的历史快照。"""
        self._previous = None

    def build(self, messages: Sequence[Message], tools: Sequence[ToolDefinition]) -> ModelContext:
        """先估算已有摘要和近期历史，严格超预算且已启用时才更新摘要。"""
        history = tuple(messages)
        definitions = tuple(tools)
        previous = self._previous
        offset = len(self._history)
        compactor = self._compactor
        summary_index = compactor.summary_index if compactor else None
        if (
            previous is not None
            and len(history) >= offset
            and (len(history) == offset or history[offset].role != "tool")
            and _same_input(definitions, previous._tools)
            and _same_input(history[:offset], self._history)
        ):
            suffix = deepcopy(history[offset:])
            history = self._history + suffix
            inputs = previous._messages + suffix
            definitions = previous._tools
        else:
            previous = None
            history = deepcopy(history)
            definitions = deepcopy(definitions)
            inputs = history
            if compactor is not None and compactor.summary is not None:
                until = compactor.summary_until
                if not _same_input(history[:until], self._history[:until]):
                    # 新历史校验或摘要失败时，旧摘要必须仍与上次成功的快照一致。
                    summary_index = None
                else:
                    inputs = compactor.view(history)

        row = estimate_context(
            inputs,
            definitions,
            self._estimator,
            previous.stats if previous else None,
            round_number=self._round_number + 1,
            summary_index=summary_index,
            compression_sizes=self._compression_sizes,
        )
        if compactor is not None:
            if row.estimated_input_tokens > compactor.budget.input_budget_tokens:
                inputs, row = compactor.compact(
                    history,
                    definitions,
                    row,
                    reuse_summary=summary_index is not None,
                    compression_sizes=self._compression_sizes,
                )
            elif summary_index is None and compactor.summary is not None:
                compactor.reset()

        if self._budget is not None:
            row.budget = self._budget.evaluate(row.estimated_input_tokens)

        self._round_number = row.round_number
        self._history = history
        # 对外的统计会继续写入请求次数和 usage，缓存仅保留构建时的独立计数。
        self._previous = ModelContext(inputs, definitions, row.model_copy(deep=True))
        return ModelContext(inputs, definitions, row)
