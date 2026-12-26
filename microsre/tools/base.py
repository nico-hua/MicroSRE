"""将模型可见的工具描述与本地执行接口分开。"""

from collections.abc import Callable
from sys import float_info
from typing import Any, Protocol, TypedDict, runtime_checkable

from pydantic import BaseModel, JsonValue

DEFAULT_TOOL_TIMEOUT_SECONDS = 30.0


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
    """可将自身超时传给底层 I/O 的工具，普通同步工具仍只需实现 execute。"""

    def execute_with_timeout(
        self, arguments: dict[str, Any], *, timeout_seconds: float
    ) -> JsonValue:
        """在给定的秒数内执行，超时时抛出 TimeoutError。"""
        ...


def resolve_tool_timeout(tool: Tool) -> float:
    """装配时解析工具可选的超时属性，秒数必须能表示为有限正浮点数。"""
    value = getattr(tool, "timeout_seconds", DEFAULT_TOOL_TIMEOUT_SECONDS)
    if (
        isinstance(value, bool)
        or not isinstance(value, (int, float))
        or not 0 < value <= float_info.max
    ):
        raise ValueError(f"工具 {tool.name} 的 timeout_seconds 必须为有限正数")
    return float(value)


def describe_tool(tool: Tool) -> ToolDefinition:
    """校验工具参数的对象结构，禁止将超时元数据声明为参数或别名。"""
    schema = tool.parameters.model_json_schema()
    # Function Calling 和 ToolCall 都要求参数是 JSON 对象。
    properties = schema.get("properties", {})
    if schema.get("type") != "object" or not isinstance(properties, dict):
        raise ValueError(f"工具 {tool.name} 的参数 Schema 必须描述 JSON 对象")
    if "timeout_seconds" in tool.parameters.model_fields or "timeout_seconds" in properties:
        raise ValueError(f"工具 {tool.name} 不能将 timeout_seconds 声明为模型参数")
    return ToolDefinition(
        name=tool.name,
        description=tool.description,
        parameters=schema | {"additionalProperties": False},
    )


def execute_tool(
    tool: Tool, arguments: dict[str, Any], timeout_seconds: float, clock: Callable[[], float]
) -> JsonValue:
    """按工具自身时限执行，迟到的返回值和异常均按 TimeoutError 处理。"""
    started = clock()
    try:
        if isinstance(tool, TimeoutAwareTool):
            output = tool.execute_with_timeout(arguments, timeout_seconds=timeout_seconds)
        else:
            output = tool.execute(arguments)
    except Exception as exc:
        if clock() - started >= timeout_seconds:
            raise TimeoutError from exc
        raise
    # 普通同步函数只能在返回后检查耗时，不能靠后台线程强制中断。
    if clock() - started >= timeout_seconds:
        raise TimeoutError
    return output
