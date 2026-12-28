"""测试共用的内置工具清单、离线模型、时钟和日志查询工具。"""

import time
from collections.abc import Callable, Sequence
from copy import deepcopy
from typing import Any

from pydantic import BaseModel, Field

from microsre.agent.messages import Message
from microsre.llm.base import LLMClient
from microsre.tools.base import ToolDefinition

# 独立记录命令级注册顺序，避免被测工厂漏注册工具时同步改变预期。
BUILTIN_NAMES = ["get_current_time", "submit_report", "ask_user", "reply_to_user", "read_evidence"]


class FakeLLM(LLMClient):
    """按轮返回预设消息，或根据本轮实际输入生成回复。"""

    def __init__(
        self,
        *replies: Message | BaseException | Callable[[Sequence[Message]], Message],
        max_retries: int = 2,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        """准备回复脚本，并为每次模型请求保留独立快照。"""
        super().__init__(max_retries=max_retries, sleep=sleep)
        self.replies = iter(replies)
        self.histories: list[list[Message]] = []
        self.tools: list[list[ToolDefinition]] = []

    def chat(
        self,
        messages: Sequence[Message],
        tools: Sequence[ToolDefinition],
    ) -> Message:
        """在返回回复前记录输入，避免后续追加消息影响早期断言。"""
        self.histories.append(deepcopy(list(messages)))
        self.tools.append(deepcopy(list(tools)))
        reply = next(self.replies, None)
        if reply is None:
            raise AssertionError("发生了预期之外的模型调用")
        if isinstance(reply, BaseException):
            raise reply
        return reply(messages) if callable(reply) else reply


class FakeClock:
    """通过显式推进秒数模拟单调时钟，不等待真实时间。"""

    def __init__(self) -> None:
        """每个场景从零开始记录时间与等待间隔。"""
        self.now = 0.0
        self.waits: list[float] = []

    def __call__(self) -> float:
        """读取当前模拟时刻。"""
        return self.now

    def sleep(self, seconds: float) -> None:
        """记录退避时长并推进时钟。"""
        self.waits.append(seconds)
        self.now += seconds


class LogQuery(BaseModel):
    """日志查询必须指定服务，最多返回 100 条记录。"""

    service: str = Field(min_length=1)
    limit: int = Field(default=10, ge=1, le=100)


class FakeTool:
    """按服务名返回本地日志或触发指定的工具异常。"""

    description = "查询指定服务的日志"
    parameters: type[BaseModel] = LogQuery

    def __init__(self, logs: dict[str, str | Exception], name: str = "fake_logs") -> None:
        """初始化日志样例和实际执行记录。"""
        self.name = name
        self.logs = logs
        self.calls: list[dict[str, Any]] = []

    def execute(self, arguments: dict[str, Any]) -> str:
        """记录已校验的参数，并模拟一次只读查询。"""
        self.calls.append(arguments)
        response = self.logs[arguments["service"]]
        if isinstance(response, Exception):
            raise response
        return response
