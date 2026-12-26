"""按注册顺序管理本地工具和模型可见的定义。"""

from collections.abc import Iterable
from copy import deepcopy
from dataclasses import dataclass

from microsre.tools.base import Tool, ToolDefinition, describe_tool, resolve_tool_timeout


@dataclass(frozen=True, slots=True)
class RegisteredTool:
    """保存工具实例、注册时确定的超时和模型定义。"""

    tool: Tool
    timeout_seconds: float
    _definition: ToolDefinition

    @property
    def definition(self) -> ToolDefinition:
        """按需复制嵌套的参数 Schema，单纯查找工具时无需复制。"""
        return deepcopy(self._definition)


class ToolRegistry:
    """按名称管理工具，每个实例独立维护注册记录。"""

    def __init__(self, tools: Iterable[Tool] = ()) -> None:
        """按传入顺序逐个注册工具。"""
        self._entries: dict[str, RegisteredTool] = {}
        for tool in tools:
            self.register(tool)

    def register(self, tool: Tool) -> None:
        """校验名称、超时和参数定义，全部成功后才写入记录。"""
        name = tool.name
        if not isinstance(name, str) or not name.strip():
            raise ValueError("工具名称不能为空")
        if name in self._entries:
            raise ValueError(f"工具名称重复：{name}")

        entry = RegisteredTool(
            tool=tool,
            timeout_seconds=resolve_tool_timeout(tool),
            _definition=describe_tool(tool),
        )
        self._entries[name] = entry

    def get(self, name: str) -> RegisteredTool | None:
        """按原名称查找注册记录，未知工具返回 None。"""
        return self._entries.get(name)

    def get_definitions(self) -> list[ToolDefinition]:
        """按注册顺序返回独立的工具定义副本，供一次模型请求使用。"""
        return [entry.definition for entry in self._entries.values()]

    def list_names(self) -> list[str]:
        """按注册顺序返回工具名称列表。"""
        return list(self._entries)
