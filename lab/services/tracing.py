"""实验服务的追踪生命周期、W3C 上下文传播和安全的手动埋点。"""

import asyncio
import os
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager, contextmanager

from fastapi import FastAPI, Request
from opentelemetry.context import Context
from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import BatchSpanProcessor, SpanExporter
from opentelemetry.sdk.trace.sampling import ALWAYS_ON
from opentelemetry.trace import INVALID_SPAN, Span, SpanKind, StatusCode
from opentelemetry.trace.propagation.tracecontext import TraceContextTextMapPropagator

from lab.services.models import DependencyError

_PROPAGATOR = TraceContextTextMapPropagator()


def create_exporter() -> SpanExporter:
    """由 SDK 读取 OTEL_EXPORTER_OTLP_TRACES_ENDPOINT，限制后台导出的等待时间。"""
    return OTLPSpanExporter(timeout=2)


@asynccontextmanager
async def open_tracing(app: FastAPI) -> AsyncIterator[None]:
    """每个应用独立拥有处理器和导出器，未显式开启时不启动后台线程。"""
    if os.getenv("LAB_TRACING_ENABLED", "").strip().lower() not in {"true", "1"}:
        yield
        return

    provider = TracerProvider(
        resource=Resource({"service.name": app.title}), sampler=ALWAYS_ON, shutdown_on_exit=False
    )
    try:
        processor = BatchSpanProcessor(
            create_exporter(),
            max_queue_size=2048,
            max_export_batch_size=256,
            schedule_delay_millis=1000,
        )
        provider.add_span_processor(processor)
        app.state.tracer_provider = provider
        yield
    finally:
        app.state.tracer_provider = None
        try:
            await asyncio.to_thread(provider.force_flush)
        finally:
            await asyncio.to_thread(provider.shutdown)


@contextmanager
def _span(
    request: Request,
    name: str,
    kind: SpanKind,
    attributes: dict[str, str],
    parent: Context | None = None,
) -> Iterator[Span]:
    """统一禁止 SDK 自动记录异常正文和堆栈，异常仍由原有业务逻辑处理。"""
    provider: TracerProvider | None = request.app.state.tracer_provider
    if provider is None:
        yield INVALID_SPAN
        return
    with provider.get_tracer("lab.services").start_as_current_span(
        name,
        kind=kind,
        attributes=attributes,
        context=parent,
        record_exception=False,
        set_status_on_exception=False,
    ) as span:
        yield span


def _error(span: Span, code: str) -> None:
    """错误属性只使用程序定义的分类或 HTTP 状态码。"""
    span.set_attribute("error.type", code)
    span.set_status(StatusCode.ERROR)


@contextmanager
def server_span(request: Request, route: str | None) -> Iterator[Span]:
    """仅追踪业务路由。无有效请求头时从空上下文开始，隔离同进程 ASGI 调用。"""
    if route is None or request.app.state.tracer_provider is None:
        yield INVALID_SPAN
        return
    carrier = {"traceparent": request.headers.get("traceparent", "")}
    parent = _PROPAGATOR.extract(carrier, context=Context())
    with _span(
        request,
        f"{request.method} {route}",
        SpanKind.SERVER,
        {"http.request.method": request.method, "http.route": route},
        parent,
    ) as span:
        context = span.get_span_context()
        request.state.diagnostics.update(
            trace_id=f"{context.trace_id:032x}", span_id=f"{context.span_id:016x}"
        )
        yield span


def http_status(span: Span, status: int, code: str | None = None) -> None:
    """区分本跳的错误分类和下游实际返回的 HTTP 状态。"""
    span.set_attribute("http.response.status_code", status)
    if status >= 500:
        _error(span, code or str(status))


@contextmanager
def downstream_span(
    request: Request, method: str, route: str, headers: dict[str, str]
) -> Iterator[Span]:
    """把当前 CLIENT 节点作为下一跳的父节点，只向出站请求注入追踪上下文。"""
    with _span(
        request,
        f"{method} {route}",
        SpanKind.CLIENT,
        {
            "http.request.method": method,
            "http.route": route,
            "server.address": request.app.state.downstream,
        },
    ) as span:
        if span.get_span_context().is_valid:
            _PROPAGATOR.inject(headers)
        try:
            yield span
        except Exception:
            _error(span, request.state.diagnostics.get("error_code", "downstream_error"))
            raise


@contextmanager
def storage_span(request: Request, system: str, operation: str) -> Iterator[None]:
    """按一次存储接口调用计时，不接收 SQL、连接信息、键或回执。"""
    with _span(
        request,
        f"{system} {operation}",
        SpanKind.CLIENT,
        {"db.system.name": system, "db.operation.name": operation},
    ) as span:
        try:
            yield
        except DependencyError as exc:
            _error(span, exc.code)
            raise
        except Exception:
            _error(span, "internal_error")
            raise
