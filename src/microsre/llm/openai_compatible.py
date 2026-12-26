"""支持文本问答和工具调用的 OpenAI 兼容 Chat Completions 同步客户端。"""

from collections.abc import Sequence
from json import JSONDecodeError
from math import isfinite
from typing import Self

import httpx
import openai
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
)
from microsre.llm.openai_protocol import assistant_message, message_parameters, tool_parameters
from microsre.tools.base import ToolDefinition


def _quota_exhausted(error: openai.RateLimitError) -> bool:
    """只在本地判断 429 是否明确表示额度耗尽，不把响应正文带出适配层。"""
    for field in (error.code, error.type):
        if isinstance(field, str) and field.lower() in {
            "insufficient_quota",
            "insufficient_balance",
            "billing_hard_limit_reached",
            "quota_exhausted",
            "quota_exceeded",
        }:
            return True

    # 一些兼容服务只提供文字说明。不能仅凭 quota 一词将临时限流判成余额耗尽。
    body = error.body
    message = body.get("message") if isinstance(body, dict) else error.message
    if not isinstance(message, str):
        return False
    text = message.lower().replace("_", " ")
    return any(
        phrase in text
        for phrase in (
            "exceeded your current quota",
            "insufficient quota",
            "insufficient balance",
            "quota exhausted",
            "quota exceeded",
            "余额不足",
            "额度不足",
            "额度耗尽",
        )
    )


class OpenAICompatibleClient:
    """复用一个同步 SDK 客户端，对外只接收和返回 MicroSRE 消息。"""

    def __init__(self, *, transport: httpx.BaseTransport | None = None) -> None:
        """从 .env 创建客户端。测试时可注入模拟传输层。"""
        settings = load_llm_settings()
        self._model = settings.model
        self._timeout_seconds = settings.timeout_seconds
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

    def chat(
        self,
        messages: Sequence[Message],
        tools: Sequence[ToolDefinition] = (),
        *,
        timeout_seconds: float | None = None,
    ) -> Message:
        """发送一次非流式请求，按剩余秒数缩短本次超时，不改变客户端默认值。"""
        timeout = self._timeout_seconds
        if timeout_seconds is not None:
            if not isfinite(timeout_seconds) or timeout_seconds <= 0:
                raise LLMError("模型请求的剩余时间必须为有限正数")
            timeout = min(timeout, timeout_seconds)
        payload = message_parameters(messages)
        # SDK 异常可能包含请求和服务端原文，只向调用方提供脱敏后的错误分类。
        try:
            raw = self._client.chat.completions.with_raw_response.create(
                model=self._model,
                messages=payload,
                stream=False,
                timeout=timeout,
                # 不带工具时省略这两个字段，保持原有纯文本请求格式。
                tools=tool_parameters(tools) if tools else openai.omit,
                tool_choice="auto" if tools else openai.omit,
            )
            response = raw.parse()
            # SDK 解析 usage 时会把 True、"7" 等转为整数。仅在带用量时复查同一响应的原值。
            usage = None
            if getattr(response, "usage", None) is not None:
                usage = raw.http_response.json().get("usage")
        except openai.APITimeoutError:
            raise LLMTimeoutError("模型请求超时") from None
        except openai.APIConnectionError:
            raise LLMConnectionError("无法连接模型服务") from None
        except (openai.AuthenticationError, openai.PermissionDeniedError):
            raise LLMAuthenticationError("模型服务认证失败或访问权限不足") from None
        except openai.RateLimitError as exc:
            raise LLMRateLimitError(
                "模型服务限流或额度不足", retryable=not _quota_exhausted(exc)
            ) from None
        except (openai.APIResponseValidationError, JSONDecodeError, UnicodeError, ValidationError):
            raise LLMInvalidResponseError("无法解析模型响应") from None
        except openai.APIStatusError as exc:
            if exc.status_code in (408, 504):
                raise LLMTimeoutError("模型服务返回超时") from None
            raise LLMServiceError(
                f"模型服务请求失败（HTTP {exc.status_code}）",
                retryable=exc.status_code in (500, 502, 503),
            ) from None
        except openai.OpenAIError:
            raise LLMServiceError("模型服务请求失败") from None
        return assistant_message(response, raw_usage=usage)
