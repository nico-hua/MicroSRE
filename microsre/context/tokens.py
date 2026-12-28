"""与模型和网络无关的文本 Token 估算。"""

import json
import logging
import re
from collections.abc import Sequence
from typing import Protocol

from microsre.agent.messages import Message, ToolResult
from microsre.llm.exceptions import LLMError
from microsre.llm.openai_protocol import message_parameters, tool_message_parameter, tool_parameters
from microsre.tools.base import ToolDefinition


class TokenEstimator(Protocol):
    """估算一段文本的 Token 数量，相同输入应返回相同的非负整数。"""

    def estimate(self, text: str) -> int:
        """仅估算传入的文本，不附加模型或会话的固定开销。"""
        ...


# 连续英文、十进制数字和水平空白分别成段，其他字符（含汉字和标点）逐个计数。
_SEGMENTS = re.compile(r"[A-Za-z]+|[0-9]+|[ \t]+|.", re.DOTALL)


class HeuristicTokenEstimator:
    """按字符类别近似分词，适合离线比较上下文增长，不用于计费。"""

    def estimate(self, text: str) -> int:
        """数字每三位、英文或水平空白每四个字符向上取整，其他字符各计一。"""
        total = 0
        for match in _SEGMENTS.finditer(text):
            segment = match.group()
            width = 3 if segment[0].isdigit() else 4
            total += (len(segment) + width - 1) // width
        return total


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
        texts = (m.model_dump_json(exclude_unset=True) for m in messages)
    return [_estimate(text, estimator) for text in texts]


def estimate_tool_definitions(tools: Sequence[ToolDefinition], estimator: TokenEstimator) -> int:
    """按实际请求的工具数组估算，空清单不会发送给模型。"""
    return _estimate(_compact_json(tool_parameters(tools)), estimator) if tools else 0
