"""根据模型实际使用的消息和工具定义构造逐轮输入快照。"""

import json
import logging
from collections.abc import Sequence
from typing import TYPE_CHECKING

from microsre.agent.messages import Message, ToolResult
from microsre.agent.stats import ContextRound
from microsre.context.tokens import HeuristicTokenEstimator, TokenEstimator
from microsre.llm.exceptions import LLMError
from microsre.llm.openai_protocol import message_parameters, tool_message_parameter, tool_parameters
from microsre.tools.base import ToolDefinition

if TYPE_CHECKING:
    from microsre.context.compression import ToolResultCompressor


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


def estimate_context(
    messages: Sequence[Message],
    tools: Sequence[ToolDefinition],
    estimator: TokenEstimator,
    previous: ContextRound | None,
    *,
    round_number: int | None = None,
) -> ContextRound:
    """仅估算给定消息，保留不启用压缩时的独立统计入口。"""
    return prepare_context(messages, tools, estimator, previous, round_number=round_number)[1]


def prepare_context(
    messages: Sequence[Message],
    tools: Sequence[ToolDefinition],
    estimator: TokenEstimator,
    previous: ContextRound | None,
    *,
    round_number: int | None = None,
    compressor: "ToolResultCompressor | None" = None,
) -> tuple[tuple[Message, ...], ContextRound]:
    """一次遍历新增输入，返回本轮消息和实际发送版本的计数，原消息保持不变。"""
    prepared = list(messages)
    if round_number is None:
        round_number = previous.round_number + 1 if previous else 1
    row = ContextRound(
        round_number=round_number,
        message_count=len(messages),
        tool_count=len(tools),
    )
    if previous is None:
        if tools:
            row.tool_definition_tokens = _estimate(_compact_json(tool_parameters(tools)), estimator)
    else:
        # 复用已有计数，分工具结果分布必须逐轮独立。
        row.system_tokens = previous.system_tokens
        row.user_tokens = previous.user_tokens
        row.assistant_tokens = previous.assistant_tokens
        row.tool_definition_tokens = previous.tool_definition_tokens
        row.tool_result_tokens_by_name = previous.tool_result_tokens_by_name.copy()
        row.saved_tokens = previous.saved_tokens
        row.compressed_result_count = previous.compressed_result_count
        messages = messages[previous.message_count :]

    if not messages:
        return tuple(prepared), row
    registered = {tool["name"] for tool in tools}
    names: dict[str, str] = {}
    start = len(prepared) - len(messages)
    try:
        texts = (_compact_json(payload) for payload in message_parameters(messages))
    except LLMError:
        # 非标准输入按内部消息估算，无法在相同协议下比较节省量时不压缩。
        compressor = None
        texts = (m.model_dump_json(exclude={"usage"}, exclude_unset=True) for m in messages)
    for index, (message, text) in enumerate(zip(messages, texts, strict=True), start):
        tokens = _estimate(text, estimator)
        if message.role == "system":
            row.system_tokens += tokens
        elif message.role == "user":
            row.user_tokens += tokens
        elif message.role == "assistant":
            row.assistant_tokens += tokens
            # ID 只在该批工具调用中唯一，不能用全局映射回查旧结果。
            # 未注册名称可能包含模型生成的自由文本，统计中也不保留原文。
            names = {
                call.tool_call_id: call.name if call.name in registered else "未知工具"
                for call in message.tool_calls
            }
        elif message.tool_result is not None:
            name = names.get(message.tool_result.tool_call_id, "未知工具")
            if compressor is not None and tokens > compressor.threshold_tokens:
                replacement, after = compressor.compress(
                    name, message.tool_result, original_tokens=tokens
                )
                if after < tokens:
                    prepared[index] = message.model_copy(update={"tool_result": replacement})
                    row.compressed_result_count += 1
                    row.saved_tokens += tokens - after
                    tokens = after
            distribution = row.tool_result_tokens_by_name
            distribution[name] = distribution.get(name, 0) + tokens
    return tuple(prepared), row
