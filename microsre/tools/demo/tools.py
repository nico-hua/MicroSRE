"""演示工具及其模型可见的查询参数。"""

from typing import Any

from pydantic import BaseModel, Field, JsonValue

from microsre.tools.demo.data import DemoDataSource, ServiceName


class _ServiceQuery(BaseModel, extra="forbid", strict=True):
    """限定演示环境内可查询的服务。"""

    service: ServiceName = Field(description="要查询的演示服务名称")


class _WindowQuery(_ServiceQuery):
    """日志和指标共用的回溯范围与返回条数。"""

    window_minutes: int = Field(default=10, ge=1, le=60, description="从演示时刻回溯的分钟数")
    limit: int = Field(default=10, ge=1, le=100, description="按时间倒序返回的最大条数")


class _DemoTool:
    """接收所在工具集提供的只读数据源。"""

    def __init__(self, data_source: DemoDataSource) -> None:
        """保存共享数据源，避免各工具重复创建样本。"""
        self.data_source = data_source


class QueryLogs(_DemoTool):
    """查询演示服务的日志片段。"""

    name = "query_logs"
    description = "查询演示服务日志，按时间和 trace_id 关联同一请求。"
    parameters: type[BaseModel] = _WindowQuery

    def execute(self, arguments: dict[str, Any]) -> JsonValue:
        """查询指定时间窗口内的日志。"""
        return self.data_source.query_logs(**arguments)


class QueryMetrics(_DemoTool):
    """查询演示服务的错误率和延迟。"""

    name = "query_metrics"
    description = "查询演示请求错误率（%）和 P95 耗时（毫秒），Redis 按客户端连接探测统计。"
    parameters: type[BaseModel] = _WindowQuery

    def execute(self, arguments: dict[str, Any]) -> JsonValue:
        """查询指定时间窗口内的指标。"""
        return self.data_source.query_metrics(**arguments)


class GetServiceStatus(_DemoTool):
    """查看固定演示时刻的服务状态。"""

    name = "get_service_status"
    description = "查看演示服务在最新采样时刻的可用性和探测结果。"
    parameters: type[BaseModel] = _ServiceQuery

    def execute(self, arguments: dict[str, Any]) -> JsonValue:
        """查询指定服务的探测快照。"""
        return self.data_source.get_service_status(**arguments)
