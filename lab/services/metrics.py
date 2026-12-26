"""为每个实验服务单独采集业务请求和直接依赖错误。"""

from fastapi import Request, Response
from fastapi.routing import APIRoute
from prometheus_client import (
    CONTENT_TYPE_LATEST,
    CollectorRegistry,
    Counter,
    Gauge,
    Histogram,
    generate_latest,
)
from starlette.routing import Match

# 在数据库、Redis 和两跳 HTTP 超时附近保留分界，单位为秒。
_BUCKETS = (0.001, 0.0025, 0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1, 2, 2.5, 3, 5, 7.5, 10)


class ServiceMetrics:
    """持有单个 FastAPI 应用的注册表，避免同进程多应用共享计数。"""

    def __init__(self, service: str) -> None:
        """初始化固定维度的指标，只有在途数需要在首次请求前就显示零。"""
        self._service = service
        self._registry = CollectorRegistry()
        self._requests = Counter(
            "microsre_http_requests_total",
            "已完成的业务请求数",
            ("service", "method", "route", "status_code"),
            registry=self._registry,
        )
        self._duration = Histogram(
            "microsre_http_request_duration_seconds",
            "业务请求在本服务的处理耗时（秒）",
            ("service", "method", "route"),
            buckets=_BUCKETS,
            registry=self._registry,
        )
        self._in_progress = Gauge(
            "microsre_http_requests_in_progress",
            "当前正在处理的业务请求数",
            ("service",),
            registry=self._registry,
        ).labels(service)
        self._errors = Counter(
            "microsre_dependency_errors_total",
            "直接访问存储依赖时捕获的异常数",
            ("service", "dependency", "error_code"),
            registry=self._registry,
        )

    def begin_request(self, request: Request) -> str | None:
        """在进入业务处理前匹配路由模板，未匹配和非业务请求不占用在途数。"""
        # 此时 FastAPI 还未填充 scope["route"]。只接受完整匹配，过滤任意方法和路径。
        for route in request.app.routes:
            if not isinstance(route, APIRoute) or route.path in {"/health", "/metrics"}:
                continue
            if route.matches(request.scope)[0] is Match.FULL:
                self._in_progress.inc()
                return route.path
        return None

    def finish_request(self, method: str, route: str, status: int, seconds: float) -> None:
        """在请求中间件的 finally 中收尾，与日志共用状态码和本跳耗时。"""
        self._in_progress.dec()
        self._requests.labels(self._service, method, route, str(status)).inc()
        self._duration.labels(self._service, method, route).observe(seconds)

    def dependency_error(self, dependency: str, code: str) -> None:
        """只在直接捕获存储依赖异常时记录，避免将下游 HTTP 错误重复归因。"""
        self._errors.labels(self._service, dependency, code).inc()

    async def scrape(self) -> Response:
        """导出当前应用的 Prometheus 文本快照。"""
        return Response(generate_latest(self._registry), media_type=CONTENT_TYPE_LATEST)
