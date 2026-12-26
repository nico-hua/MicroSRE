"""在内存中核对业务日志、标准输出和实际导出的 SERVER Span。"""

import json
from datetime import UTC, datetime
from typing import Any
from unittest.mock import AsyncMock

import httpx
import pytest
from opentelemetry import trace
from opentelemetry.logs import SeverityNumber, get_logger_provider
from opentelemetry.sdk.logs import ReadableLogRecord
from opentelemetry.sdk.logs.export import InMemoryLogRecordExporter, LogRecordExportResult
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

from lab.services import gateway, logs, tracing
from lab.services.models import DependencyError
from lab.tests.fakes import APPS, PURCHASE, URLS, Lab

pytestmark = pytest.mark.asyncio
Exporters = list[InMemoryLogRecordExporter]


@pytest.fixture(autouse=True)
def exporters(logs_disabled: None, monkeypatch: pytest.MonkeyPatch) -> Exporters:
    """保留后台批处理和生命周期，每次启动只替换日志出口。"""
    instances: Exporters = []

    def create() -> InMemoryLogRecordExporter:
        """不同应用使用独立的内存出口。"""
        exporter = InMemoryLogRecordExporter()
        instances.append(exporter)
        return exporter

    monkeypatch.setenv("LAB_LOGS_ENABLED", "true")
    monkeypatch.setattr(logs, "create_exporter", create)
    return instances


@pytest.fixture(autouse=True)
def spans(tracing_disabled: None, monkeypatch: pytest.MonkeyPatch) -> list[InMemorySpanExporter]:
    """从真实追踪管线获取各跳的 SERVER 标识作为对照。"""
    instances: list[InMemorySpanExporter] = []

    def create() -> InMemorySpanExporter:
        """每个应用独立释放自己的追踪出口。"""
        exporter = InMemorySpanExporter()
        instances.append(exporter)
        return exporter

    monkeypatch.setenv("LAB_TRACING_ENABLED", "true")
    monkeypatch.setattr(tracing, "create_exporter", create)
    return instances


def collect(lab: Lab, exporters: Exporters) -> list[ReadableLogRecord]:
    """主动刷新各服务，避免依赖计时器和导出顺序。"""
    providers = {app.state.logger_provider for app in lab.apps.values()}
    assert len(providers) == len(exporters) == len(APPS)
    for provider in providers:
        assert provider.force_flush()
    return [row for exporter in exporters for row in exporter.get_finished_logs()]


def payload(record: ReadableLogRecord) -> dict[str, Any]:
    """读取应由 Loki 原样保存的一行 JSON。"""
    assert isinstance(record.log_record.body, str)
    return json.loads(record.log_record.body)


async def test_checkout_and_query_match_server_spans(
    lab: Lab,
    exporters: Exporters,
    spans: list[InMemorySpanExporter],
    caplog: pytest.LogCaptureFixture,
) -> None:
    """三跳结账和两跳查单分别关联本跳 SERVER，不能误用外层或上游 CLIENT。"""
    headers = {"X-Request-ID": "buy", "Idempotency-Key": "private-marker"}
    ambient = trace.NonRecordingSpan(trace.SpanContext(trace_id=1, span_id=2, is_remote=False))
    with trace.use_span(ambient):
        checkout = await lab.client.post("/checkout", json=PURCHASE, headers=headers)
        order_id = checkout.json()["order_id"]
        path = f"/orders/{order_id}"
        query = await lab.client.get(path, headers={"X-Request-ID": "lookup"})
    assert checkout.status_code == query.status_code == 200
    records = collect(lab, exporters)
    stdout = [r.getMessage() for r in caplog.records if r.name == "lab.requests"]
    assert len(records) == len(stdout) == 5
    assert sorted(stdout) == sorted(str(row.log_record.body) for row in records)
    for app in lab.apps.values():
        assert app.state.tracer_provider.force_flush()
    servers = {
        (s.resource.attributes["service.name"], s.name): s.context
        for exporter in spans
        for s in exporter.get_finished_spans()
        if s.kind == trace.SpanKind.SERVER
    }
    expected = {
        ("buy", "gateway"): ("POST", "/checkout", 200),
        ("buy", "order"): ("POST", "/orders", 201),
        ("buy", "payment"): ("POST", "/payments", 200),
        ("lookup", "gateway"): ("GET", "/orders/{order_id}", 200),
        ("lookup", "order"): ("GET", "/orders/{order_id}", 200),
    }
    traces: dict[str, int] = {}
    for record in records:
        data = payload(record)
        assert record.log_record.severity_number == SeverityNumber.INFO
        service, request_id = data["service"], data["request_id"]
        method, route, status = expected.pop((request_id, service))
        assert record.resource.attributes["service.name"] == service
        assert (data["method"], data["route"], data["status_code"]) == (method, route, status)
        assert data["order_id"] == order_id and data["duration_ms"] >= 0
        assert data["path"] == (path if method == "GET" else route)
        assert datetime.fromisoformat(data["timestamp"]).tzinfo == UTC
        context = servers[service, f"{method} {route}"]
        assert record.log_record.trace_id == context.trace_id == int(data["trace_id"], 16)
        assert record.log_record.span_id == context.span_id == int(data["span_id"], 16)
        assert traces.setdefault(request_id, context.trace_id) == context.trace_id != 1
        assert "private-marker" not in record.to_json()
    assert len(set(traces.values())) == 2


async def test_non_business_requests_stay_local(
    lab: Lab, exporters: Exporters, caplog: pytest.LogCaptureFixture
) -> None:
    """探针、抓取、文档、未知路径和不匹配的方法仍只输出本地请求日志。"""
    for name in APPS:
        for path in ("/health", "/metrics", "/docs", "/unknown", "/checkout"):
            await lab.client.get(URLS[name] + path)
    assert len([r for r in caplog.records if r.name == "lab.requests"]) == 15
    assert not collect(lab, exporters)


@pytest.mark.parametrize("timeout", [True, False])
async def test_direct_failure_and_propagation(
    lab: Lab, exporters: Exporters, monkeypatch: pytest.MonkeyPatch, timeout: bool
) -> None:
    """只有 Payment 直接访问 Redis 失败，Order 的 PostgreSQL 字段不能作为错误归因。"""
    failure = DependencyError("redis", timeout=timeout)
    monkeypatch.setattr(lab.receipts, "save_or_get", AsyncMock(side_effect=failure))
    response = await lab.client.post("/checkout", json=PURCHASE)
    assert response.status_code == (504 if timeout else 502)
    records = collect(lab, exporters)
    assert len(records) == 3
    assert all(record.log_record.severity_number == SeverityNumber.ERROR for record in records)
    rows = {data["service"]: data for data in map(payload, records)}
    assert rows["payment"]["dependency"] == "redis"
    assert rows["payment"]["error_code"] == (
        "dependency_timeout" if timeout else "dependency_unavailable"
    )
    assert rows["payment"]["status_code"] == (504 if timeout else 503)
    assert rows["order"]["dependency"] == "postgresql"
    for name, downstream in (("gateway", "order"), ("order", "payment")):
        assert rows[name]["error_code"] == ("downstream_timeout" if timeout else "downstream_error")
        assert rows[name]["downstream"] == downstream
        assert rows[name]["downstream_status"] == rows[downstream]["status_code"]


async def test_no_private_payload_or_exception(
    lab: Lab, exporters: Exporters, monkeypatch: pytest.MonkeyPatch
) -> None:
    """异常请求也只导出一次，SDK 正文和附加字段均不记录敏感输入或异常文本。"""
    failure = RuntimeError("private-exception")
    monkeypatch.setattr(lab.orders, "create_or_get", AsyncMock(side_effect=failure))
    transport = httpx.ASGITransport(app=lab.apps["order"], raise_app_exceptions=False)
    async with httpx.AsyncClient(transport=transport, base_url=URLS["order"]) as client:
        response = await client.post(
            "/orders?token=private-query",
            json=PURCHASE,
            headers={"Authorization": "Bearer private-header", "Idempotency-Key": "private-key"},
        )
    assert response.status_code == 500
    (record,) = collect(lab, exporters)
    data = payload(record)
    assert data["status_code"] == 500 and data["path"] == data["route"] == "/orders"
    assert "private-" not in record.to_json() and "amount_cents" not in record.to_json()


async def test_independent_switches_and_shutdown(
    exporters: Exporters,
    spans: list[InMemorySpanExporter],
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """切换导出开关并重启，核对尾批刷新、资源释放及无追踪时的上下文隔离。"""
    monkeypatch.setenv("ORDER_URL", URLS["order"])
    monkeypatch.setenv("LAB_TRACING_ENABLED", "false")
    before = get_logger_provider()
    app = gateway.create_app()
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app)) as client:
        async with app.router.lifespan_context(app):
            assert get_logger_provider() is before
            ambient = trace.NonRecordingSpan(
                trace.SpanContext(trace_id=1, span_id=2, is_remote=False)
            )
            with trace.use_span(ambient):
                assert (await client.post("http://gateway/checkout", json={})).status_code == 422
        assert not spans and app.state.logger_provider is None
        (exporter,) = exporters
        (record,) = exporter.get_finished_logs()
        assert record.log_record.severity_number == SeverityNumber.WARN
        data = payload(record)
        assert data["status_code"] == 422 and "trace_id" not in data and "span_id" not in data
        assert record.log_record.trace_id == record.log_record.span_id == 0
        assert exporter.export([]) is LogRecordExportResult.FAILURE

        monkeypatch.setenv("LAB_TRACING_ENABLED", "true")
        monkeypatch.setenv("LAB_LOGS_ENABLED", "false")
        async with app.router.lifespan_context(app):
            assert app.state.logger_provider is None
            assert (await client.post("http://gateway/checkout", json={})).status_code == 422
    assert exporters == [exporter] and get_logger_provider() is before
    assert len(spans[0].get_finished_spans()) == 1
    assert len([r for r in caplog.records if r.name == "lab.requests"]) == 2
