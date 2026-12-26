"""从固定的本地样本读取服务日志、指标和探测状态。"""

from datetime import UTC, datetime, timedelta
from typing import Any, Literal, NamedTuple

from pydantic import BaseModel, Field, JsonValue

from microsre.tools.base import Tool

ServiceName = Literal["gateway", "order", "payment", "redis"]
_AS_OF = datetime(2026, 1, 1, 12, tzinfo=UTC)


class _ServiceQuery(BaseModel, extra="forbid", strict=True):
    """限定演示环境内可查询的服务。"""

    service: ServiceName = Field(description="要查询的演示服务名称")


class _WindowQuery(_ServiceQuery):
    """日志和指标共用的回溯范围与返回条数。"""

    window_minutes: int = Field(default=10, ge=1, le=60, description="从演示时刻回溯的分钟数")
    limit: int = Field(default=10, ge=1, le=100, description="按时间倒序返回的最大条数")


class _Sample(NamedTuple):
    """同一时刻的一条代表性日志、错误率百分比和 P95 耗时。"""

    minutes_ago: int
    message: str
    error_rate_pct: int
    p95_latency_ms: int


# 每组按时间倒序排列。Redis 数据来自客户端探测，连接被拒绝时也能记录失败耗时。
_SAMPLES: dict[ServiceName, tuple[_Sample, ...]] = {
    "gateway": (
        _Sample(0, "POST /checkout: order returned 502", 18, 905),
        _Sample(2, "POST /checkout: order returned 502", 16, 870),
        _Sample(5, "POST /checkout: order returned 502", 8, 540),
        _Sample(8, "POST /checkout: 200 OK", 0, 96),
        _Sample(15, "POST /checkout: 200 OK", 0, 92),
    ),
    "order": (
        _Sample(0, "POST /orders: payment returned 503", 25, 873),
        _Sample(2, "POST /orders: payment returned 503", 22, 844),
        _Sample(5, "POST /orders: payment returned 503", 12, 510),
        _Sample(8, "POST /orders: 201 Created", 0, 78),
        _Sample(15, "POST /orders: 201 Created", 0, 74),
    ),
    "payment": (
        _Sample(0, "Redis connection refused", 100, 840),
        _Sample(2, "Redis retry budget exhausted, returning 503", 100, 815),
        _Sample(5, "Redis connection refused, retrying", 48, 481),
        _Sample(8, "Payment authorized", 0, 54),
        _Sample(15, "Payment authorized", 0, 49),
    ),
    "redis": (
        _Sample(0, "TCP probe to redis:6379 refused", 100, 1),
        _Sample(2, "TCP probe to redis:6379 refused", 100, 2),
        _Sample(5, "TCP probe to redis:6379 refused", 50, 2),
        _Sample(8, "TCP probe to redis:6379 succeeded", 0, 1),
        _Sample(15, "TCP probe to redis:6379 succeeded", 0, 1),
    ),
}


def _timestamp(minutes_ago: int = 0) -> str:
    """将演示时钟的相对分钟数转换成 UTC 时间戳。"""
    return (_AS_OF - timedelta(minutes=minutes_ago)).strftime("%Y-%m-%dT%H:%M:%SZ")


def _window(arguments: dict[str, Any]) -> list[_Sample]:
    """保留查询起点的样本，再按条数限制返回最新记录。"""
    samples = _SAMPLES[arguments["service"]]
    recent = [item for item in samples if item.minutes_ago <= arguments["window_minutes"]]
    return recent[: arguments["limit"]]


class _QueryLogs:
    """查询演示服务的日志片段。"""

    name = "query_logs"
    description = "查询演示服务日志，按时间和 trace_id 关联同一请求。"
    parameters: type[BaseModel] = _WindowQuery

    def execute(self, arguments: dict[str, Any]) -> JsonValue:
        """按时间倒序返回日志。"""
        service = arguments["service"]
        logs: list[JsonValue] = [
            {
                "timestamp": _timestamp(item.minutes_ago),
                "level": "ERROR" if item.error_rate_pct else "INFO",
                "message": item.message,
                # 应用层共享请求标识，独立的连接探测只能按时间关联。
                "trace_id": None if service == "redis" else f"checkout-{item.minutes_ago}",
            }
            for item in _window(arguments)
        ]
        return {"service": service, "as_of": _timestamp(), "logs": logs}


class _QueryMetrics:
    """查询演示服务的错误率和延迟。"""

    name = "query_metrics"
    description = "查询演示请求错误率（%）和 P95 耗时（毫秒），Redis 按客户端连接探测统计。"
    parameters: type[BaseModel] = _WindowQuery

    def execute(self, arguments: dict[str, Any]) -> JsonValue:
        """按时间倒序返回各个采样时刻的指标。"""
        metrics: list[JsonValue] = [
            {
                "timestamp": _timestamp(item.minutes_ago),
                "error_rate_pct": item.error_rate_pct,
                "p95_latency_ms": item.p95_latency_ms,
            }
            for item in _window(arguments)
        ]
        return {"service": arguments["service"], "as_of": _timestamp(), "metrics": metrics}


class _GetServiceStatus:
    """查看固定演示时刻的服务状态。"""

    name = "get_service_status"
    description = "查看演示服务在最新采样时刻的可用性和探测结果。"
    parameters: type[BaseModel] = _ServiceQuery

    def execute(self, arguments: dict[str, Any]) -> JsonValue:
        """返回当前服务的探测快照。"""
        service = arguments["service"]
        return {
            "service": service,
            "as_of": _timestamp(),
            "status": "unavailable" if service == "redis" else "degraded",
            "detail": _SAMPLES[service][0].message,
        }


def create_demo_tools() -> tuple[Tool, ...]:
    """创建本次调查使用的只读工具。"""
    return _QueryLogs(), _QueryMetrics(), _GetServiceStatus()
