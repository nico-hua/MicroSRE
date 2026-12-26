"""独立于模型供应商的同步调用接口。"""

from collections.abc import Sequence
from typing import Protocol

from microsre.agent.messages import Message
from microsre.tools.base import ToolDefinition


class LLMClient(Protocol):
    """根据当前对话和可用工具完成一次模型决策。"""

    def chat(self, messages: Sequence[Message], tools: Sequence[ToolDefinition]) -> Message:
        """返回一条 assistant 消息，其中可包含多个工具请求。"""
        ...
