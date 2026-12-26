"""根据当前目录的配置装配一个独立的工具注册器。"""

from microsre.config.tools import ToolConfigurationError, load_tool_settings
from microsre.tools.builtin import builtin_factories
from microsre.tools.registry import ToolRegistry


def load_tool_registry() -> ToolRegistry:
    """先检查全部名称，再按配置顺序构造并注册选中的工具。"""
    selected = load_tool_settings().builtin
    factories = builtin_factories()
    # 空数组显式关闭工具，只有未指定时才使用默认顺序。
    names = list(factories) if selected is None else selected
    for name in names:
        if name not in factories:
            raise ToolConfigurationError(
                f"tools.toml 的 tools.builtin 包含未知工具 {name!r}。"
                f"可选工具有 {'、'.join(factories)}。"
            )
    return ToolRegistry(factories[name]() for name in names)
