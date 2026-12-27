"""根据模型实际使用的消息和工具定义构造逐轮输入快照。"""

import json
import logging
from collections.abc import Iterator, Sequence

from microsre.agent.messages import Message
from microsre.agent.stats import ContextRound
from microsre.context.tokens import HeuristicTokenEstimator, TokenEstimator
from microsre.llm.exceptions import LLMError
from microsre.llm.openai_protocol import message_parameters, tool_parameters
from microsre.tools.base import ToolDefinition


def _compact_json(value: object) -> str:
    """保留非 ASCII 字符和协议中已有的嵌套 JSON 转义。"""
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), allow_nan=False)


def _message_texts(messages: Sequence[Message]) -> Iterator[str]:
    """优先使用 Chat Completions 格式，其他客户端的非标准输入按内部消息估算。"""
    try:
        payloads = message_parameters(messages)
    except LLMError:
        # 例如自定义模型给出非有限数值。是否拒绝发送由实际客户端决定，统计不拦截。
        for message in messages:
            yield message.model_dump_json(exclude={"usage"}, exclude_unset=True)
    else:
        for payload in payloads:
            yield _compact_json(payload)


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


def estimate_context(
    messages: Sequence[Message],
    tools: Sequence[ToolDefinition],
    estimator: TokenEstimator,
    previous: ContextRound | None,
    *,
    round_number: int | None = None,
) -> ContextRound:
    """按管理器核验过的前缀增量估算，缓存失效时从头统计当前轮。"""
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
        messages = messages[previous.message_count :]

    if not messages:
        return row
    registered = {tool["name"] for tool in tools}
    names: dict[str, str] = {}
    for message, text in zip(messages, _message_texts(messages), strict=True):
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
            distribution = row.tool_result_tokens_by_name
            distribution[name] = distribution.get(name, 0) + tokens
    return row
