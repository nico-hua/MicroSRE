"""根据模型实际使用的消息和工具定义构造逐轮输入快照。"""

import json
import logging
from collections.abc import Mapping, Sequence

from microsre.agent.messages import Message, ToolResult
from microsre.agent.stats import ContextRound
from microsre.context.tokens import HeuristicTokenEstimator, TokenEstimator
from microsre.llm.exceptions import LLMError
from microsre.llm.openai_protocol import message_parameters, tool_message_parameter, tool_parameters
from microsre.tools.base import ToolDefinition


def _compact_json(value: object) -> str:
    """保留非 ASCII 字符和协议中已有的嵌套 JSON 转义。"""
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), allow_nan=False)


def _estimate(text: str, estimator: TokenEstimator) -> int:
    """只将序列化文本交给估算器，不传递可变的消息或工具定义。"""
    try:
        tokens = estimator.estimate(text)
        if type(tokens) is not int or tokens < 0:
            raise ValueError("估算值必须是非负整数")
        return tokens
    except Exception:
        # 注入的估算器可能拒绝某些特殊文本。仅降级当前片段，不干扰模型重试。
        logging.getLogger(__name__).warning("Token 估算器不可用，本片段改用默认估算。")
        return HeuristicTokenEstimator().estimate(text)


def estimate_tool_tokens(result: ToolResult, estimator: TokenEstimator) -> int:
    """单条结果按实际工具消息计量，包含外层调用标识和内层 JSON 转义。"""
    return _estimate(_compact_json(tool_message_parameter(result)), estimator)


def estimate_message_tokens(messages: Sequence[Message], estimator: TokenEstimator) -> list[int]:
    """按实际协议逐条估算，可供主模型、历史批次和独立摘要请求共用。"""
    if not messages:
        return []
    try:
        texts = (_compact_json(payload) for payload in message_parameters(messages))
    except LLMError:
        # 单独检查尚未配对的消息时仍能提供估算，实际发送前由协议层校验。
        texts = (m.model_dump_json(exclude={"usage"}, exclude_unset=True) for m in messages)
    return [_estimate(text, estimator) for text in texts]


def estimate_context(
    messages: Sequence[Message],
    tools: Sequence[ToolDefinition],
    estimator: TokenEstimator,
    previous: ContextRound | None,
    *,
    round_number: int | None = None,
    summary_index: int | None = None,
    compression_sizes: Mapping[str, tuple[int, int]] | None = None,
) -> ContextRound:
    """仅计量实际输入，前缀和工具定义均未改变时复用上轮计数。"""
    if round_number is None:
        round_number = previous.round_number + 1 if previous else 1
    row = ContextRound(
        round_number=round_number,
        message_count=len(messages),
        tool_count=len(tools),
    )
    start = 0
    if previous is None:
        if tools:
            row.tool_definition_tokens = _estimate(_compact_json(tool_parameters(tools)), estimator)
    else:
        row.system_tokens = previous.system_tokens
        row.user_tokens = previous.user_tokens
        row.assistant_tokens = previous.assistant_tokens
        row.summary_tokens = previous.summary_tokens
        row.tool_definition_tokens = previous.tool_definition_tokens
        row.tool_result_tokens_by_name = previous.tool_result_tokens_by_name.copy()
        row.saved_tokens = previous.saved_tokens
        row.compressed_result_count = previous.compressed_result_count
        start = previous.message_count

    suffix = messages[start:]
    registered = {tool["name"] for tool in tools}
    names: dict[str, str] = {}
    sizes = estimate_message_tokens(suffix, estimator)
    for index, (message, tokens) in enumerate(zip(suffix, sizes, strict=True), start):
        if index == summary_index:
            row.summary_tokens += tokens
        elif message.role == "system":
            row.system_tokens += tokens
        elif message.role == "user":
            row.user_tokens += tokens
        elif message.role == "assistant":
            row.assistant_tokens += tokens
            # ID 只在该批工具调用中唯一，未注册名称也可能包含模型生成的自由文本。
            names = {
                call.tool_call_id: call.name if call.name in registered else "未知工具"
                for call in message.tool_calls
            }
        elif message.tool_result is not None:
            result = message.tool_result
            name = names.get(result.tool_call_id, "未知工具")
            distribution = row.tool_result_tokens_by_name
            distribution[name] = distribution.get(name, 0) + tokens
            # 被摘要覆盖或被调用方替换的记录不再沿用原先的压缩收益。
            if (
                compression_sizes
                and result.evidence_id is not None
                and result.evidence_id in compression_sizes
                and isinstance(result.result, dict)
                and result.result.get("compressed") is True
            ):
                before, after = compression_sizes[result.evidence_id]
                if tokens == after:
                    row.saved_tokens += before - after
                    row.compressed_result_count += 1
    return row
