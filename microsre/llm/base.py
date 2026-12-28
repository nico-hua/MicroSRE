"""独立于模型供应商的同步请求与重试策略。"""

import time
from abc import ABC, abstractmethod
from collections.abc import Callable, Sequence
from copy import deepcopy

from microsre.agent.messages import Message
from microsre.llm.exceptions import LLMError
from microsre.tools.base import ToolDefinition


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

    @abstractmethod
    def chat(self, messages: Sequence[Message], tools: Sequence[ToolDefinition]) -> Message:
        """请求模型一次，返回助手消息。"""
        ...

    def chat_with_retry(
        self, messages: Sequence[Message], tools: Sequence[ToolDefinition] = ()
    ) -> Message:
        """获取一次决策。每次尝试使用独立副本，最终失败时原样抛出模型异常。"""
        delay = 1.0
        remaining = self._max_retries
        while True:
            try:
                # 客户端可能就地修改嵌套参数、Schema 或结果，不能污染下一次尝试。
                reply = self.chat(deepcopy(list(messages)), deepcopy(list(tools)))
            except LLMError as exc:
                if not exc.retryable or not remaining:
                    raise
                remaining -= 1
                self._sleep(delay)
                delay *= 2
            else:
                return reply.model_copy(deep=True)
