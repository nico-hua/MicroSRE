"""本地只读演示工具集及兼容入口。"""

from microsre.tools.base import Tool
from microsre.tools.demo.data import ServiceName
from microsre.tools.demo.toolset import DemoToolset

__all__ = ["DemoToolset", "ServiceName", "create_demo_tools"]


def create_demo_tools() -> tuple[Tool, ...]:
    """保留原有调用方式，每次创建一组独立的演示工具。"""
    return DemoToolset().get_tools()
