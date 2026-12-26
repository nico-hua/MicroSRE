"""将模型可见的工具描述与本地执行接口分开。"""

from typing import Any, Protocol, TypedDict, runtime_checkable

from pydantic import BaseModel, JsonValue


class ToolDefinition(TypedDict):
    """提供给模型的工具名称、用途和参数 JSON Schema。"""

    name: str
    description: str
    parameters: dict[str, Any]


class Tool(Protocol):
    """工具通过 Pydantic 模型声明输入参数，由执行循环负责校验。"""

    name: str
    description: str
    parameters: type[BaseModel]

    def execute(self, arguments: dict[str, Any]) -> JsonValue:
        """接收校验后包含默认值的参数，返回可序列化的查询结果。"""
        ...


@runtime_checkable
class TimeoutAwareTool(Tool, Protocol):
    """可将剩余时限传给底层 I/O 的工具，普通同步工具仍只需实现 execute。"""

    def execute_with_timeout(
        self, arguments: dict[str, Any], *, timeout_seconds: float
    ) -> JsonValue:
        """在给定的秒数内执行，超时时抛出 TimeoutError。"""
        ...
