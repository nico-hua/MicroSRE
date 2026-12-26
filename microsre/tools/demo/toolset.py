"""组装共享同一组故障样本的演示工具。"""

from microsre.tools.base import Tool
from microsre.tools.demo.data import DemoDataSource
from microsre.tools.demo.tools import GetServiceStatus, QueryLogs, QueryMetrics


class DemoToolset:
    """为一次演示创建独立的数据源和三个只读工具。"""

    name = "demo"
    description = "查询本地模拟故障场景中的服务日志、指标和状态。"

    def __init__(self) -> None:
        """在构造时完成装配，后续获取工具时复用原有实例。"""
        self.data_source = DemoDataSource()
        self._tools = (
            QueryLogs(self.data_source),
            QueryMetrics(self.data_source),
            GetServiceStatus(self.data_source),
        )

    def get_tools(self) -> tuple[Tool, ...]:
        """按日志、指标、服务状态的顺序返回本组工具。"""
        return self._tools
