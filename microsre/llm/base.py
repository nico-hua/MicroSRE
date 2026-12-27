"""独立于模型供应商的同步请求与重试策略。"""

import time
from abc import ABC, abstractmethod
from collections.abc import Callable, Sequence
from copy import copy, deepcopy
from dataclasses import dataclass
from typing import Self

from microsre.agent.messages import Message
from microsre.llm.exceptions import LLMError
from microsre.tools.base import ToolDefinition


@dataclass(frozen=True, slots=True)
class ChatResult:
    """一次模型决策的助手回复及实际请求次数，包含首次请求。"""

    message: Message
    attempts: int


class LLMClient(ABC):
    """子类实现单次请求，基类在同一份逻辑输入上处理可恢复错误。"""

    def __init__(
        self, *, max_retries: int = 2, sleep: Callable[[float], None] = time.sleep
    ) -> None:
        """设置额外重试次数和按秒等待的函数。"""
        self._max_retries = self._validate_retries(max_retries)
        self._sleep = sleep

    @staticmethod
    def _validate_retries(value: int) -> int:
        """显式拒绝布尔值和非整数，零表示只发起一次请求。"""
        if type(value) is not int or value < 0:
            raise ValueError("max_retries 必须为非负整数")
        return value

    def with_retry_options(
        self, *, max_retries: int | None = None, sleep: Callable[[float], None] | None = None
    ) -> Self:
        """兼容已有调用方的显式覆盖，共享连接池且不改写原客户端的重试设置。"""
        client = copy(self)
        if max_retries is not None:
            client._max_retries = self._validate_retries(max_retries)
        if sleep is not None:
            client._sleep = sleep
        return client

    @abstractmethod
    def chat(self, messages: Sequence[Message], tools: Sequence[ToolDefinition]) -> Message:
        """请求模型一次，返回助手消息及服务实际报告的 Token 用量。"""
        ...

    def chat_with_retry(
        self, messages: Sequence[Message], tools: Sequence[ToolDefinition] = ()
    ) -> ChatResult:
        """获取一次决策。每次尝试使用独立副本，最终失败时原样抛出模型异常。"""
        attempts = 0
        delay = 1.0
        while True:
            attempts += 1
            try:
                # 客户端可能就地修改嵌套参数、Schema 或结果，不能污染下一次尝试。
                reply = self.chat(deepcopy(list(messages)), deepcopy(list(tools)))
            except LLMError as exc:
                if not exc.retryable or attempts > self._max_retries:
                    exc.attempts = attempts
                    raise
                self._sleep(delay)
                delay *= 2
            else:
                return ChatResult(message=reply.model_copy(deep=True), attempts=attempts)
