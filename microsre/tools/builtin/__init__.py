"""按默认注册顺序声明内置工具工厂。"""

from collections.abc import Callable

from microsre.tools.base import Tool
from microsre.tools.builtin.current_time import GetCurrentTime


def builtin_factories() -> dict[str, Callable[[], Tool]]:
    """每次加载创建独立的工厂表，只有选中的工具才会实例化。"""
    return {GetCurrentTime.name: GetCurrentTime}
