"""离线检查各服务的请求标识、结构化访问日志和下游配置。"""

import json
import logging
from contextlib import nullcontext
from datetime import UTC, datetime
from functools import partial
from uuid import UUID

import httpx
import pytest
from fastapi import FastAPI

from lab.services import gateway, order, payment
from lab.services.models import DependencyError
from lab.tests.fakes import MemoryOrders

pytestmark = pytest.mark.asyncio


def request_records(caplog: pytest.LogCaptureFixture) -> list[dict[str, object]]:
    """只检查实验服务的 JSON 日志，排除 HTTPX 自身的测试输出。"""
    return [
        json.loads(record.getMessage())
        for record in caplog.records
        if record.name == "lab.requests"
    ]


@pytest.mark.parametrize(
    "app,name", [(gateway.app, "gateway"), (order.app, "order"), (payment.app, "payment")]
)
async def test_health_records_request_without_logging_private_data(
    app: FastAPI, name: str, caplog: pytest.LogCaptureFixture
) -> None:
    """每个请求只产生一条记录，不保存请求头和查询串。"""
    caplog.set_level(logging.INFO, logger="lab.requests")
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://lab"
    ) as client:
        response = await client.get(
            "/health?token=private-marker",
            headers={"X-Request-ID": "check-01", "Authorization": "Bearer private-marker"},
        )
    assert response.status_code == 200 and response.headers["X-Request-ID"] == "check-01"
    (data,) = request_records(caplog)
    assert data["request_id"] == "check-01" and data["service"] == name
    assert data["method"] == "GET" and data["path"] == "/health"
    assert data["status_code"] == 200
    assert isinstance(data["duration_ms"], (int, float)) and data["duration_ms"] >= 0
    assert datetime.fromisoformat(str(data["timestamp"])).tzinfo == UTC
    assert "private-marker" not in str(data)


@pytest.mark.parametrize("request_id", ["", "x" * 129, "a b"])
async def test_validation_errors_get_safe_ids(
    request_id: str, caplog: pytest.LogCaptureFixture
) -> None:
    """非法标识在进入服务时替换，校验失败时也能按响应头查到日志。"""
    caplog.set_level(logging.INFO, logger="lab.requests")
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=gateway.app), base_url="http://lab"
    ) as client:
        response = await client.post(
            "/checkout",
            json={"amount_cents": "private-marker"},
            headers={"X-Request-ID": request_id},
        )
    assert response.status_code == 422
    (data,) = request_records(caplog)
    assert data["request_id"] == response.headers["X-Request-ID"] != request_id
    assert UUID(response.headers["X-Request-ID"]).version == 4
    assert data["status_code"] == 422 and data["path"] == "/checkout"
    assert "private-marker" not in str(data)


@pytest.mark.parametrize(
    "address",
    ["file:///private-marker", "http://user:private-marker@order", "http://order/?private-marker"],
)
async def test_bad_downstream_config_fails_at_startup(
    address: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """非法地址在启动阶段报错，错误文本只说明配置项和约束。"""
    monkeypatch.setenv("ORDER_URL", address)
    with pytest.raises(ValueError, match="ORDER_URL") as error:
        async with gateway.app.router.lifespan_context(gateway.app):
            pytest.fail("非法地址不应通过启动检查")
    assert "private-marker" not in str(error.value)


async def test_order_startup_failure_closes_http(monkeypatch: pytest.MonkeyPatch) -> None:
    """数据库配置错误时，已进入生命周期的支付 HTTP 客户端也会被释放。"""
    monkeypatch.setenv("PGPORT", "private-marker")
    monkeypatch.setenv("PAYMENT_URL", "http://payment.invalid")
    service = order.create_app()
    with pytest.raises(DependencyError):
        async with service.router.lifespan_context(service):
            pytest.fail("非法数据库配置不能完成启动")
    assert service.state.client.is_closed


@pytest.mark.parametrize(
    "app,key,path,downstream",
    [
        (order.app, "PAYMENT_URL", "/orders", "payment"),
        (gateway.app, "ORDER_URL", "/checkout", "order"),
    ],
)
async def test_client_lifetime_and_failure_log(
    app: FastAPI,
    key: str,
    path: str,
    downstream: str,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """客户端按启动时配置复用，退出时关闭，错误日志可区分响应错误和连接失败。"""
    monkeypatch.setenv(key, "http://upstream.invalid:8888")
    if app is order.app:
        app = order.create_app(lambda: nullcontext(MemoryOrders()))
    caplog.set_level(logging.INFO, logger="lab.requests")
    requests: list[httpx.Request] = []

    async def reply(request: httpx.Request) -> httpx.Response:
        """只在传输层模拟两个不同故障，确保没有真实出站请求。"""
        requests.append(request)
        if len(requests) == 1:
            return httpx.Response(503, text="private-marker")
        raise httpx.ConnectError("private-marker", request=request)

    monkeypatch.setattr(
        httpx, "AsyncClient", partial(httpx.AsyncClient, transport=httpx.MockTransport(reply))
    )
    async with app.router.lifespan_context(app):
        outbound = app.state.client
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://lab"
        ) as caller:
            for status, code in ((502, "downstream_error"), (503, "downstream_unavailable")):
                response = await caller.post(path, json={"amount_cents": 100})
                assert response.status_code == status
                assert response.json() == {"detail": {"service": downstream, "code": code}}
                assert app.state.client is outbound and not outbound.is_closed
    assert outbound.is_closed
    assert len(requests) == 2
    for request in requests:
        assert request.url.host == "upstream.invalid" and request.url.port == 8888
        assert all(0 < t <= 10 for t in request.extensions["timeout"].values())

    first, second = request_records(caplog)
    assert first["downstream"] == second["downstream"] == downstream
    assert first["downstream_status"] == 503 and first["status_code"] == 502
    assert first["error_code"] == "downstream_error"
    assert second["status_code"] == 503 and second.get("downstream_status") is None
    assert second["error_code"] == "downstream_unavailable"
    assert first["request_id"] != second["request_id"]
    assert "private-marker" not in str([first, second])
