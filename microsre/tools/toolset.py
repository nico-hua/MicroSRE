"""按数据源或业务职责组织工具，在注册前展开工具集。"""

from collections.abc import Iterable, Sequence
from typing import Protocol

from microsre.tools.base import Tool


class Toolset(Protocol):
    """管理一组工具及其共享依赖，名称和描述仅供本地装配使用。"""

    name: str
    description: str

    def get_tools(self) -> Sequence[Tool]:
        """按声明顺序返回工具实例。"""
        ...


def collect_tools(toolsets: Iterable[Toolset]) -> tuple[Tool, ...]:
    """按输入顺序展开工具集，拒绝空白或重复的工具集名称。"""
    names: set[str] = set()
    tools: list[Tool] = []
    for toolset in toolsets:
        name = toolset.name
        if not isinstance(name, str) or not name.strip():
            raise ValueError("工具集名称不能为空")
        if name in names:
            raise ValueError(f"工具集名称重复：{name}")
        names.add(name)
        # 只校验工具集名称，具体工具的名称冲突由 ToolRegistry 统一处理。
        tools.extend(toolset.get_tools())
    return tuple(tools)
