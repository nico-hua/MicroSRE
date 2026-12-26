"""通过内存导出器验证真实中间件、HTTP 传播和存储调用生成的追踪数据。"""

import asyncio
import json
from unittest.mock import AsyncMock

import httpx
import pytest
from opentelemetry import trace
from opentelemetry.sdk.trace import ReadableSpan
from opentelemetry.sdk.trace.export import SpanExportResult
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from opentelemetry.trace import SpanKind, StatusCode

from lab.services import gateway, tracing
from lab.services.models import DependencyError, PaymentResult
from lab.tests.fakes import APPS, PURCHASE, URLS, Lab

pytestmark = pytest.mark.asyncio
Exporters = list[InMemorySpanExporter]


@pytest.fixture(autouse=True)
def exporters(tracing_disabled: None, monkeypatch: pytest.MonkeyPatch) -> Exporters:
    """在服务启动前替换出口，保留各自的 SDK、批处理器和生命周期。"""
    instances: Exporters = []

    def create() -> InMemorySpanExporter:
        """每个应用分配独立出口，防止共享者提前释放其他服务的资源。"""
        exporter = InMemorySpanExporter()
        instances.append(exporter)
        return exporter

    monkeypatch.setenv("LAB_TRACING_ENABLED", "true")
    monkeypatch.setattr(tracing, "create_exporter", create)
    return instances


def collect(lab: Lab, exporters: Exporters) -> list[ReadableSpan]:
    """主动刷新各应用，读取本轮调用后清空，避免依赖定时导出的先后顺序。"""
    assert len(exporters) == len(APPS)
    for app in lab.apps.values():
        assert app.state.tracer_provider.force_flush()
    spans = [span for exporter in exporters for span in exporter.get_finished_spans()]
    for exporter in exporters:
        exporter.clear()
    return spans


def find(spans: list[ReadableSpan], service: str, name: str) -> ReadableSpan:
    """按服务和操作查找唯一节点，重复埋点也会失败。"""
    (span,) = [
        s for s in spans if s.resource.attributes["service.name"] == service and s.name == name
    ]
    return span


async def test_checkout_trace_and_logs(
    lab: Lab, exporters: Exporters, caplog: pytest.LogCaptureFixture
) -> None:
    """核对全部八个节点、真实出站请求头和三跳访问日志。"""
    trace_id, parent_id = "0" * 31 + "a", "0" * 15 + "b"
    headers = {
        "traceparent": f"00-{trace_id}-{parent_id}-01",
        "X-Request-ID": "checkout-01",
        "Idempotency-Key": "private-marker",
        "Authorization": "Bearer private-marker",
    }
    result = await lab.client.post("/checkout", json=PURCHASE, headers=headers)
    assert result.status_code == 200
    spans = collect(lab, exporters)
    assert len(spans) == len({s.context.span_id for s in spans}) == 8
    assert all(s.context.trace_id == int(trace_id, 16) for s in spans)
    assert all(s.status.status_code != StatusCode.ERROR for s in spans)
    serialized = "".join(s.to_json() for s in spans)
    for forbidden in ("private-marker", "amount_cents", result.json()["order_id"]):
        assert forbidden not in serialized

    logs = [json.loads(r.getMessage()) for r in caplog.records if r.name == "lab.requests"]
    assert len(logs) == 3 and "private-marker" not in str(logs)
    servers = {}
    for name, route, code in (
        ("gateway", "/checkout", 200),
        ("order", "/orders", 201),
        ("payment", "/payments", 200),
    ):
        span = servers[name] = find(spans, name, f"POST {route}")
        assert span.kind is SpanKind.SERVER
        assert span.attributes["http.request.method"] == "POST"
        assert span.attributes["http.route"] == route
        assert span.attributes["http.response.status_code"] == code
        assert span.parent and span.parent.is_remote
        if name == "gateway":
            assert span.parent.span_id == int(parent_id, 16)
        (record,) = [row for row in logs if row["service"] == name]
        assert record["request_id"] == "checkout-01" and record["trace_id"] == trace_id
        assert record["span_id"] == f"{span.context.span_id:016x}"

    # 同进程 ASGI 可能继承调用者上下文，必须核对 HTTP 载体与远端父节点。
    for source, target, call in zip(APPS[:-1], APPS[1:], lab.calls[1:], strict=True):
        client = find(spans, source, f"POST {call.url.path}")
        assert client.kind is SpanKind.CLIENT
        assert client.attributes["server.address"] == target
        assert client.parent == servers[source].context
        assert client.attributes["http.response.status_code"] == lab.responses[target].status_code
        assert call.headers["traceparent"] == f"00-{trace_id}-{client.context.span_id:016x}-01"
        parent = servers[target].parent
        assert parent and parent.span_id == client.context.span_id

    for name, db, operation in (
        ("order", "postgresql", "create_or_get"),
        ("order", "postgresql", "finish"),
        ("payment", "redis", "SET"),
    ):
        span = find(spans, name, f"{db} {operation}")
        assert span.kind is SpanKind.CLIENT and span.parent == servers[name].context
        assert span.attributes["db.system.name"] == db
        assert span.attributes["db.operation.name"] == operation


async def test_replay_and_query_only_record_actual_calls(lab: Lab, exporters: Exporters) -> None:
    """已支付订单重放不再支付，查单只读数据库且路径标签不含订单号。"""
    headers = {"Idempotency-Key": "replay"}
    result = await lab.client.post("/checkout", json=PURCHASE, headers=headers)
    collect(lab, exporters)
    replay = await lab.client.post("/checkout", json=PURCHASE, headers=headers)
    assert replay.json() == result.json()
    assert sorted(s.name for s in collect(lab, exporters)) == [
        "POST /checkout",
        "POST /orders",
        "POST /orders",
        "postgresql create_or_get",
    ]
    order_id = result.json()["order_id"]
    assert (await lab.client.get(f"/orders/{order_id}")).status_code == 200
    spans = collect(lab, exporters)
    assert sorted(s.name for s in spans) == ["GET /orders/{order_id}"] * 3 + ["postgresql get"]
    assert all(order_id not in s.to_json() for s in spans)
    for name in APPS:
        for path in ("/metrics", "/health", "/docs", "/unknown"):
            response = await lab.client.get(URLS[name] + path)
            assert "trace_id" not in response.text and "span_id" not in response.text
    assert not collect(lab, exporters)


async def test_concurrent_roots_are_independent(
    lab: Lab, exporters: Exporters, monkeypatch: pytest.MonkeyPatch
) -> None:
    """两笔结账在 Redis 操作重叠，不继承进程内未通过 HTTP 传入的父节点。"""
    barrier = asyncio.Barrier(2)

    async def save(receipt: PaymentResult) -> PaymentResult:
        """确保两个请求同时进入存储层。"""
        await asyncio.wait_for(barrier.wait(), 3)
        return receipt

    monkeypatch.setattr(lab.receipts, "save_or_get", save)
    parent = trace.NonRecordingSpan(trace.SpanContext(trace_id=1, span_id=2, is_remote=False))
    with trace.use_span(parent):
        responses = await asyncio.gather(
            *(lab.client.post("/checkout", json=PURCHASE) for _ in range(2))
        )
        assert trace.get_current_span() is parent
    assert all(r.status_code == 200 for r in responses)
    spans = collect(lab, exporters)
    ids = {s.context.trace_id for s in spans}
    assert len(ids) == 2 and 1 not in ids
    for trace_id in ids:
        chain = [s for s in spans if s.context.trace_id == trace_id]
        assert len(chain) == 8
        (root,) = [s for s in chain if s.parent is None]
        assert root.name == "POST /checkout"
        assert all(s.parent is None or s.parent.trace_id == trace_id for s in chain)


@pytest.mark.parametrize("timeout", [True, False])
async def test_redis_failure_and_propagation(
    lab: Lab, exporters: Exporters, monkeypatch: pytest.MonkeyPatch, timeout: bool
) -> None:
    """数据库创建成功，Redis 失败，上游报告传播错误，没有虚构的回写。"""
    failure = DependencyError("redis", timeout=timeout)
    monkeypatch.setattr(lab.receipts, "save_or_get", AsyncMock(side_effect=failure))
    response = await lab.client.post("/checkout", json=PURCHASE)
    assert response.status_code == (504 if timeout else 502)
    spans = collect(lab, exporters)
    assert len(spans) == 7 and not any(s.name == "postgresql finish" for s in spans)
    created = find(spans, "order", "postgresql create_or_get")
    for span in spans:
        assert (span.status.status_code is StatusCode.ERROR) == (span is not created)
    direct = "dependency_timeout" if timeout else "dependency_unavailable"
    propagated = "downstream_timeout" if timeout else "downstream_error"
    assert find(spans, "payment", "redis SET").attributes["error.type"] == direct
    assert find(spans, "payment", "POST /payments").attributes["error.type"] == direct
    assert find(spans, "order", "POST /orders").attributes["error.type"] == propagated
    assert find(spans, "gateway", "POST /checkout").attributes["error.type"] == propagated


async def test_database_error_stops_before_payment(
    lab: Lab, exporters: Exporters, monkeypatch: pytest.MonkeyPatch
) -> None:
    """首笔落库失败时，只记录到数据库为止的四个节点。"""
    failure = DependencyError("postgresql")
    monkeypatch.setattr(lab.orders, "create_or_get", AsyncMock(side_effect=failure))
    assert (await lab.client.post("/checkout", json=PURCHASE)).status_code == 502
    spans = collect(lab, exporters)
    assert len(spans) == 4 and all(s.status.status_code is StatusCode.ERROR for s in spans)
    create = find(spans, "order", "postgresql create_or_get")
    assert create.attributes["error.type"] == "dependency_unavailable"
    assert not any("payment" in s.name or "redis" in s.name for s in spans)


async def test_unexpected_error_does_not_export_traceback(
    lab: Lab, exporters: Exporters, monkeypatch: pytest.MonkeyPatch
) -> None:
    """存储层原始异常仍向上传递，SDK 不应将异常文本或回溯写入事件。"""
    failure = RuntimeError("private-marker")
    monkeypatch.setattr(lab.orders, "create_or_get", AsyncMock(side_effect=failure))
    with pytest.raises(RuntimeError, match="private-marker"):
        await lab.client.post(URLS["order"] + "/orders", json=PURCHASE)
    spans = collect(lab, exporters)
    assert len(spans) == 2
    for span in spans:
        assert span.status.status_code is StatusCode.ERROR
        assert "private-marker" not in span.to_json()
    assert find(spans, "order", "POST /orders").attributes["http.response.status_code"] == 500


@pytest.mark.parametrize("failure", [httpx.ConnectError, httpx.ReadTimeout])
async def test_network_errors_are_sanitized(
    lab: Lab, exporters: Exporters, failure: type[httpx.RequestError]
) -> None:
    """网络错误只记录安全分类，异常事件和状态描述不能带出原始异常。"""

    def fail(request: httpx.Request) -> httpx.Response:
        """模拟包含敏感连接信息的 HTTP 传输异常。"""
        raise failure("private-marker", request=request)

    lab.overrides["order"] = fail
    response = await lab.client.post("/checkout", json=PURCHASE)
    assert response.status_code == (503 if failure is httpx.ConnectError else 504)
    spans = collect(lab, exporters)
    assert len(spans) == 2
    for span in spans:
        assert span.status.status_code is StatusCode.ERROR
        assert span.attributes["error.type"] == response.json()["detail"]["code"]
        assert "private-marker" not in span.to_json()


async def test_lifespan_flushes_and_closes_exporter(
    exporters: Exporters, monkeypatch: pytest.MonkeyPatch
) -> None:
    """退出时刷新末批数据并释放出口，关闭开关后重启不创建追踪资源。"""
    monkeypatch.setenv("ORDER_URL", URLS["order"])
    before = trace.get_tracer_provider()
    app = gateway.create_app()
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app)) as client:
        async with app.router.lifespan_context(app):
            response = await client.post("http://gateway/checkout", json={})
            assert response.status_code == 422
        (exporter,) = exporters
        (span,) = exporter.get_finished_spans()
        assert span.name == "POST /checkout" and span.attributes["http.response.status_code"] == 422
        assert exporter.export([]) is SpanExportResult.FAILURE
        monkeypatch.setenv("LAB_TRACING_ENABLED", "false")
        async with app.router.lifespan_context(app):
            assert app.state.tracer_provider is None
            assert (await client.post("http://gateway/checkout", json={})).status_code == 422
    assert exporters == [exporter] and trace.get_tracer_provider() is before
