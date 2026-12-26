"""基于 OpenAI 兼容 Chat Completions API 的同步文本客户端。"""

from collections.abc import Sequence
from json import JSONDecodeError
from typing import Self

import httpx
import openai
from openai.types.chat import ChatCompletion, ChatCompletionMessageParam
from pydantic import ValidationError

from microsre.agent.messages import Message
from microsre.config import load_llm_settings
from microsre.llm.exceptions import (
    LLMAuthenticationError,
    LLMConnectionError,
    LLMError,
    LLMInvalidResponseError,
    LLMRateLimitError,
    LLMServiceError,
    LLMTimeoutError,
    LLMUnsupportedToolError,
)
from microsre.tools.base import ToolDefinition


class OpenAICompatibleClient:
    """复用一个同步 SDK 客户端，对外只接收和返回 MicroSRE 消息。"""

    def __init__(self, *, transport: httpx.BaseTransport | None = None) -> None:
        """从 .env 创建客户端。测试时可注入模拟传输层。"""
        settings = load_llm_settings()
        self._model = settings.model
        self._client = openai.OpenAI(
            api_key=settings.api_key.get_secret_value(),
            base_url=str(settings.base_url),
            timeout=settings.timeout_seconds,
            max_retries=0,
            http_client=httpx.Client(transport=transport, trust_env=False),
        )
        # SDK 默认会从进程环境补入组织和项目头，不能把这些信息发给兼容服务。
        self._client.organization = None
        self._client.project = None

    def __enter__(self) -> Self:
        """允许在同一个上下文中执行多次问答。"""
        return self

    def __exit__(self, *exc_info: object) -> None:
        """离开上下文时释放连接。"""
        self.close()

    def close(self) -> None:
        """关闭 SDK 持有的 HTTP 连接池。"""
        self._client.close()

    def chat(self, messages: Sequence[Message], tools: Sequence[ToolDefinition] = ()) -> Message:
        """发送一次非流式请求，返回助手的文本消息。"""
        if tools:
            raise LLMUnsupportedToolError("文本客户端暂不支持工具定义")
        payload = _text_messages(messages)
        # SDK 异常可能包含请求和服务端原文，只向调用方提供脱敏后的错误分类。
        try:
            response = self._client.chat.completions.create(
                model=self._model, messages=payload, stream=False
            )
        except openai.APITimeoutError:
            raise LLMTimeoutError("模型请求超时") from None
        except openai.APIConnectionError:
            raise LLMConnectionError("无法连接模型服务") from None
        except (openai.AuthenticationError, openai.PermissionDeniedError):
            raise LLMAuthenticationError("模型服务认证失败或访问权限不足") from None
        except openai.RateLimitError:
            raise LLMRateLimitError("模型服务限流或额度不足") from None
        except (openai.APIResponseValidationError, JSONDecodeError, UnicodeError, ValidationError):
            raise LLMInvalidResponseError("无法解析模型响应") from None
        except openai.APIStatusError as exc:
            if exc.status_code in (408, 504):
                raise LLMTimeoutError("模型服务返回超时") from None
            raise LLMServiceError(f"模型服务请求失败（HTTP {exc.status_code}）") from None
        except openai.OpenAIError:
            raise LLMServiceError("模型服务请求失败") from None
        return _assistant_message(response)


def _text_messages(messages: Sequence[Message]) -> list[ChatCompletionMessageParam]:
    """构建独立的请求体，拒绝会在纯文本转换中丢失信息的历史。"""
    if not messages:
        raise LLMError("模型请求至少需要一条消息")
    payload: list[ChatCompletionMessageParam] = []
    for message in messages:
        if message.role == "tool" or message.tool_calls or message.tool_result is not None:
            raise LLMUnsupportedToolError("文本客户端暂不支持包含工具调用或结果的历史")
        if not message.content:
            raise LLMError("文本消息缺少内容")
        if message.role == "system":
            payload.append({"role": "system", "content": message.content})
        elif message.role == "user":
            payload.append({"role": "user", "content": message.content})
        else:
            payload.append({"role": "assistant", "content": message.content})
    return payload


def _assistant_message(response: ChatCompletion) -> Message:
    """校验服务返回的候选消息，防止将工具请求或空响应误当成最终回答。"""
    choices = getattr(response, "choices", None)
    if not isinstance(choices, list) or not choices:
        raise LLMInvalidResponseError("模型未返回候选消息")
    for choice in choices:
        message = getattr(choice, "message", None)
        if (
            getattr(choice, "finish_reason", None) in ("tool_calls", "function_call")
            or getattr(message, "tool_calls", None)
            or getattr(message, "function_call", None) is not None
        ):
            raise LLMUnsupportedToolError("文本客户端暂不支持模型返回的工具请求")

    message = getattr(choices[0], "message", None)
    content = getattr(message, "content", None)
    if (
        getattr(message, "role", None) != "assistant"
        or not isinstance(content, str)
        or not content.strip()
    ):
        raise LLMInvalidResponseError("模型未返回有效的助手文本")
    return Message(role="assistant", content=content)
