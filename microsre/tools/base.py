"""将模型可见的工具描述与本地执行接口分开。"""

import re
from abc import abstractmethod
from copy import deepcopy
from sys import float_info
from typing import Any, LiteralString, Protocol, TypedDict, runtime_checkable

from pydantic import BaseModel, JsonValue

DEFAULT_TOOL_TIMEOUT_SECONDS = 30.0
DEFAULT_MAX_CONCURRENCY = 4


class ToolArgumentError(ValueError):
    """可向模型提供本地固定的修正提示，原始异常参数始终不对外展示。"""

    def __init__(self, *args: object, hint: LiteralString | None = None) -> None:
        """hint 仅填写代码中的常量，禁止拼入用户输入或服务端错误。"""
        if hint and not args:
            args = (hint,)
        super().__init__(*args)
        self.hint = hint


class ToolDefinition(TypedDict):
    """提供给模型的工具名称、用途和参数 JSON Schema。"""

    name: str
    description: str
    parameters: dict[str, Any]


class Tool(Protocol):
    """注册器按 Pydantic 模型或 JSON Schema 校验输入。

    线程安全的工具可声明 supports_concurrency = True。共享同一非并发资源的工具
    用 concurrency_group 指向该资源实例。只有返回已限量诊断数据的工具才声明
    provides_evidence = True。这些本地属性不进入模型可见的工具定义。
    """

    name: str
    description: str

    @property
    def parameters(self) -> type[BaseModel] | dict[str, Any]:
        """提供只读的参数定义，具体工具可直接用类属性声明。"""
        ...

    @abstractmethod
    def execute(self, arguments: dict[str, Any]) -> JsonValue:
        """接收已校验的参数，返回可序列化的查询结果。"""
        ...


@runtime_checkable
class TimeoutAwareTool(Tool, Protocol):
    """可将自身超时传给底层 I/O 的工具，普通同步工具仍只需实现 execute。"""

    def execute_with_timeout(
        self, arguments: dict[str, Any], *, timeout_seconds: float
    ) -> JsonValue:
        """在给定的秒数内执行，超时时抛出 TimeoutError。"""
        ...


def validate_tool_name(name: str) -> None:
    """注册名称须符合模型的函数名约束，错误中不回显未校验的名称。"""
    if not isinstance(name, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", name):
        raise ValueError("工具名称必须由 1 至 64 个 ASCII 字母、数字、下划线或连字符组成")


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
    parameters = tool.parameters
    if isinstance(parameters, dict):
        # 原生 Schema 的可选字段和附加字段由声明方决定，不强加 Pydantic 的策略。
        schema = deepcopy(parameters)
    elif isinstance(parameters, type) and issubclass(parameters, BaseModel):
        if "timeout_seconds" in parameters.model_fields:
            raise ValueError(f"工具 {tool.name} 不能将 timeout_seconds 声明为模型参数")
        schema = parameters.model_json_schema() | {"additionalProperties": False}
    else:
        raise ValueError("工具参数必须是 Pydantic 模型或 JSON Schema 对象")
    # Function Calling 和 ToolCall 都要求参数是 JSON 对象。
    properties = schema.get("properties", {})
    if schema.get("type") != "object" or not isinstance(properties, dict):
        raise ValueError(f"工具 {tool.name} 的参数 Schema 必须描述 JSON 对象")
    required = schema.get("required", [])
    if "timeout_seconds" in properties or (
        isinstance(required, list) and "timeout_seconds" in required
    ):
        raise ValueError(f"工具 {tool.name} 不能将 timeout_seconds 声明为模型参数")
    return ToolDefinition(name=tool.name, description=tool.description, parameters=schema)
