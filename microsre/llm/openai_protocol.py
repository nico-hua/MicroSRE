"""在 MicroSRE 消息和 Chat Completions 的 function 协议之间转换。"""

from __future__ import annotations

import json
import math
from collections.abc import Sequence
from typing import TYPE_CHECKING

from microsre.agent.messages import Message, ToolCall, ToolResult
from microsre.agent.stats import TokenUsage
from microsre.llm.exceptions import LLMError, LLMInvalidResponseError, LLMUnsupportedToolError
from microsre.tools.base import ToolDefinition

if TYPE_CHECKING:
    # 离线统计也复用请求转换，运行时只需要普通字典和消息对象。
    from openai.types.chat import (
        ChatCompletion,
        ChatCompletionFunctionToolParam,
        ChatCompletionMessageFunctionToolCallParam,
        ChatCompletionMessageParam,
    )


def tool_parameters(tools: Sequence[ToolDefinition]) -> list[ChatCompletionFunctionToolParam]:
    """保留本地工具的名称、描述和完整参数 JSON Schema。"""
    return [
        {
            "type": "function",
            "function": {
                "name": tool["name"],
                "description": tool["description"],
                "parameters": tool["parameters"],
            },
        }
        for tool in tools
    ]


def _call_parameter(call: ToolCall) -> ChatCompletionMessageFunctionToolCallParam:
    """回放模型的原始参数，不混入工具执行时补充的默认值。"""
    try:
        arguments = json.dumps(
            call.arguments, ensure_ascii=False, allow_nan=False, separators=(",", ":")
        )
    except (ValueError, TypeError, RecursionError):
        raise LLMError("历史消息中的工具参数无法编码为 JSON") from None
    return {
        "id": call.tool_call_id,
        "type": "function",
        "function": {"name": call.name, "arguments": arguments},
    }


def tool_message_parameter(result: ToolResult) -> ChatCompletionMessageParam:
    """工具消息的实际请求结构，供历史转换与压缩候选估算复用。"""
    return {
        "role": "tool",
        "tool_call_id": result.tool_call_id,
        "content": result.model_dump_json(),
    }


def message_parameters(messages: Sequence[Message]) -> list[ChatCompletionMessageParam]:
    """按原顺序转换历史，发送前确保每批工具请求与结果一一配对。"""
    if not messages:
        raise LLMError("模型请求至少需要一条消息")
    payload: list[ChatCompletionMessageParam] = []
    pending: set[str] = set()
    for message in messages:
        if message.role == "tool":
            result = message.tool_result
            if result is None or result.tool_call_id not in pending:
                raise LLMError("工具结果缺少匹配的调用或已重复回填")
            pending.remove(result.tool_call_id)
            payload.append(tool_message_parameter(result))
        elif pending:
            raise LLMError("工具请求尚未全部回填，不能插入其他消息")
        elif message.tool_calls:
            pending = {call.tool_call_id for call in message.tool_calls}
            payload.append(
                {
                    "role": "assistant",
                    "content": message.content,
                    "tool_calls": [_call_parameter(call) for call in message.tool_calls],
                }
            )
        elif not message.content:
            raise LLMError("文本消息缺少内容")
        elif message.role == "system":
            payload.append({"role": "system", "content": message.content})
        elif message.role == "user":
            payload.append({"role": "user", "content": message.content})
        else:
            payload.append({"role": "assistant", "content": message.content})
    if pending:
        raise LLMError("消息历史缺少工具执行结果")
    return payload


def _finite_float(value: str) -> float:
    """拒绝标准库 JSON 解码器默认接受的 NaN、无穷大和浮点溢出。"""
    number = float(value)
    if not math.isfinite(number):
        raise ValueError("工具参数必须是有限数值")
    return number


def _parse_call(call: object) -> ToolCall:
    """只校验 function 协议，具体业务字段由工具注册器按工具定义校验。"""
    call_id = getattr(call, "id", None)
    function = getattr(call, "function", None)
    name = getattr(function, "name", None)
    arguments = getattr(function, "arguments", None)
    if (
        getattr(call, "type", None) != "function"
        or not isinstance(call_id, str)
        or not call_id.strip()
        or not isinstance(name, str)
        or not name.strip()
        or not isinstance(arguments, str)
    ):
        raise LLMInvalidResponseError("模型返回的工具调用结构无效")
    parsed = json.loads(arguments, parse_float=_finite_float, parse_constant=_finite_float)
    if not isinstance(parsed, dict):
        raise LLMInvalidResponseError("工具参数必须是 JSON 对象")
    return ToolCall(tool_call_id=call_id, name=name, arguments=parsed)


def _token_usage(usage: object) -> TokenUsage | None:
    """逐项保留服务实际报告的计数，不推算缺失值，也不因用量异常丢弃回答。"""
    if not isinstance(usage, dict):
        return None
    counts: dict[str, int] = {}
    for field in ("prompt_tokens", "completion_tokens", "total_tokens"):
        value = usage.get(field)
        # bool 是 int 的子类，不能把 True 当作 1 Token。
        if type(value) is int and value >= 0:
            counts[field] = value
    return TokenUsage(**counts) if counts else None


def assistant_message(response: ChatCompletion, *, raw_usage: object = None) -> Message:
    """解析首个候选回复，整批调用通过校验后再交给执行循环。"""
    choices = getattr(response, "choices", None)
    if not isinstance(choices, list) or not choices:
        raise LLMInvalidResponseError("模型未返回候选消息")
    choice = choices[0]
    message = getattr(choice, "message", None)
    reason = getattr(choice, "finish_reason", None)
    if reason == "function_call" or getattr(message, "function_call", None) is not None:
        raise LLMUnsupportedToolError("不支持旧版 function_call 协议")
    if getattr(message, "role", None) != "assistant":
        raise LLMInvalidResponseError("模型未返回助手消息")

    calls = getattr(message, "tool_calls", None)
    if calls is None:
        calls = []
    if not isinstance(calls, list) or (reason == "tool_calls" and not calls):
        raise LLMInvalidResponseError("模型返回的工具调用列表无效")
    if calls and reason in ("length", "content_filter"):
        # 已返回的单条调用可能完整，但不能据此执行被截断或过滤的整批请求。
        raise LLMInvalidResponseError("模型返回的工具调用不完整")
    try:
        # 复用 Message 对内容和同轮 ID 唯一性的校验，不能把伴随文本误当作最终答案。
        return Message(
            role="assistant",
            content=getattr(message, "content", None),
            tool_calls=[_parse_call(call) for call in calls],
            usage=_token_usage(raw_usage),
        )
    except (ValueError, RecursionError):
        # JSON 和 Pydantic 错误可能带有原始响应或参数，避免传播给调用方。
        raise LLMInvalidResponseError("模型返回的助手消息或工具参数无效") from None
