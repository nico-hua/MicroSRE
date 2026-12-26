"""固定采样时刻的模拟服务数据和只读查询。"""

from datetime import UTC, datetime, timedelta
from typing import Literal, NamedTuple

from pydantic import JsonValue

ServiceName = Literal["gateway", "order", "payment", "redis"]
_AS_OF = datetime(2026, 1, 1, 12, tzinfo=UTC)


class _Sample(NamedTuple):
    """同一时刻的一条代表性日志、错误率百分比和 P95 耗时。"""

    minutes_ago: int
    message: str
    error_rate_pct: int
    p95_latency_ms: int


def _timestamp(minutes_ago: int = 0) -> str:
    """将相对固定采样时刻的分钟数转换成 UTC 时间戳。"""
    return (_AS_OF - timedelta(minutes=minutes_ago)).strftime("%Y-%m-%dT%H:%M:%SZ")


class SimulatedDataSource:
    """为同一注册器中的三个模拟工具提供一致的日志、指标和状态快照。"""

    def __init__(self) -> None:
        """创建固定样本，查询时只返回新构造的结果。"""
        # 每组按时间倒序排列。Redis 数据来自客户端探测，连接被拒绝时也能记录失败耗时。
        self._samples: dict[ServiceName, tuple[_Sample, ...]] = {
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

    def _window(self, service: ServiceName, window_minutes: int, limit: int) -> list[_Sample]:
        """保留查询起点的样本，再按条数限制返回最新记录。"""
        recent = [item for item in self._samples[service] if item.minutes_ago <= window_minutes]
        return recent[:limit]

    def query_logs(
        self, service: ServiceName, window_minutes: int, limit: int
    ) -> dict[str, JsonValue]:
        """按时间倒序返回日志，同一请求经过的应用服务共享调用标识。"""
        logs: list[JsonValue] = [
            {
                "timestamp": _timestamp(item.minutes_ago),
                "level": "ERROR" if item.error_rate_pct else "INFO",
                "message": item.message,
                # Redis 连接探测独立于应用请求，只能按时间关联。
                "trace_id": None if service == "redis" else f"checkout-{item.minutes_ago}",
            }
            for item in self._window(service, window_minutes, limit)
        ]
        return {"source": "simulated", "service": service, "as_of": _timestamp(), "logs": logs}

    def query_metrics(
        self, service: ServiceName, window_minutes: int, limit: int
    ) -> dict[str, JsonValue]:
        """按时间倒序返回各个采样时刻的指标。"""
        metrics: list[JsonValue] = [
            {
                "timestamp": _timestamp(item.minutes_ago),
                "error_rate_pct": item.error_rate_pct,
                "p95_latency_ms": item.p95_latency_ms,
            }
            for item in self._window(service, window_minutes, limit)
        ]
        return {
            "source": "simulated",
            "service": service,
            "as_of": _timestamp(),
            "metrics": metrics,
        }

    def get_service_status(self, service: ServiceName) -> dict[str, JsonValue]:
        """返回固定采样时刻的状态和最新探测详情。"""
        return {
            "source": "simulated",
            "service": service,
            "as_of": _timestamp(),
            "status": "unavailable" if service == "redis" else "degraded",
            "detail": self._samples[service][0].message,
        }
