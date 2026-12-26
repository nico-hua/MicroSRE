"""模拟工具及其模型可见的查询参数。"""

from typing import Any

from pydantic import BaseModel, Field, JsonValue

from microsre.tools.base import Tool
from microsre.tools.builtin.data import ServiceName, SimulatedDataSource


class _ServiceQuery(BaseModel, extra="forbid", strict=True):
    """限定模拟环境内可查询的服务。"""

    service: ServiceName = Field(description="要查询的模拟服务名称")


class _WindowQuery(_ServiceQuery):
    """日志和指标共用的回溯范围与返回条数。"""

    window_minutes: int = Field(default=10, ge=1, le=60, description="从固定采样时刻回溯的分钟数")
    limit: int = Field(default=10, ge=1, le=100, description="按时间倒序返回的最大条数")


class _SimulatedDataMixin:
    """为模拟查询工具提供共享数据源的构造方法。"""

    # 数据源只读，查询结果每次独立构造。
    supports_concurrency = True

    def __init__(self, data_source: SimulatedDataSource) -> None:
        """保存共享数据源，避免各工具重复创建样本。"""
        self.data_source = data_source


class QueryLogs(_SimulatedDataMixin, Tool):
    """查询模拟服务的日志片段。"""

    name = "query_logs"
    description = "查询本地模拟日志，按采样时间和 trace_id 关联同一请求。"
    parameters: type[BaseModel] = _WindowQuery

    def execute(self, arguments: dict[str, Any]) -> JsonValue:
        """查询指定时间窗口内的日志。"""
        return self.data_source.query_logs(**arguments)


class QueryMetrics(_SimulatedDataMixin, Tool):
    """查询模拟服务的错误率和延迟。"""

    name = "query_metrics"
    description = "查询本地模拟指标，含错误率（%）和 P95 耗时（毫秒），Redis 按客户端探测统计。"
    parameters: type[BaseModel] = _WindowQuery

    def execute(self, arguments: dict[str, Any]) -> JsonValue:
        """查询指定时间窗口内的指标。"""
        return self.data_source.query_metrics(**arguments)


class GetServiceStatus(_SimulatedDataMixin, Tool):
    """查看固定模拟时刻的服务状态。"""

    name = "get_service_status"
    description = "查看本地模拟数据中服务在固定采样时刻的可用性和探测结果。"
    parameters: type[BaseModel] = _ServiceQuery

    def execute(self, arguments: dict[str, Any]) -> JsonValue:
        """查询指定服务的探测快照。"""
        return self.data_source.get_service_status(**arguments)
