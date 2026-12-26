"""按默认注册顺序声明内置工具工厂。"""

from collections.abc import Callable
from functools import cache

from microsre.tools.base import Tool
from microsre.tools.builtin.current_time import GetCurrentTime
from microsre.tools.builtin.data import SimulatedDataSource
from microsre.tools.builtin.tools import GetServiceStatus, QueryLogs, QueryMetrics


def builtin_factories() -> dict[str, Callable[[], Tool]]:
    """每次加载创建独立的工厂表，只有选中的工具才会实例化。"""
    # 缓存只属于本次加载，首个模拟工具使用时才初始化样本。
    data_source = cache(SimulatedDataSource)
    return {
        GetCurrentTime.name: GetCurrentTime,
        QueryLogs.name: lambda: QueryLogs(data_source()),
        QueryMetrics.name: lambda: QueryMetrics(data_source()),
        GetServiceStatus.name: lambda: GetServiceStatus(data_source()),
    }
