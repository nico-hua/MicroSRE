"""将模型可见的工具描述与本地执行接口分开。"""

from typing import Any, Protocol, TypedDict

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
