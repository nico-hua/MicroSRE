"""独立于模型供应商的同步调用接口。"""

from collections.abc import Sequence
from typing import Protocol

from microsre.agent.messages import Message
from microsre.tools.base import ToolDefinition


class LLMClient(Protocol):
    """根据当前对话和可用工具完成一次模型决策。"""

    def chat(
        self,
        messages: Sequence[Message],
        tools: Sequence[ToolDefinition],
        *,
        timeout_seconds: float | None = None,
    ) -> Message:
        """按本轮剩余秒数限制请求，返回助手消息及服务实际报告的 Token 用量。"""
        ...
