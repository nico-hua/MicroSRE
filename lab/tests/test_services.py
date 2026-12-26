"""在进程内运行三项 ASGI 服务，离线检查结账链路和故障恢复。"""

import json
import re
from collections.abc import AsyncIterator, Callable
from functools import partial
from uuid import UUID, uuid4

import httpx
import pytest
import pytest_asyncio

from lab.services import gateway, order, payment

pytestmark = pytest.mark.asyncio

APPS = {"gateway": gateway.app, "order": order.app, "payment": payment.app}
URLS = {name: f"http://{name}.invalid:8123" for name in APPS}
PURCHASE = {"amount_cents": 2599, "currency": "CNY"}


class Lab:
    """记录真实应用间的请求与响应，只在指定的下游边界注入故障。"""

    def __init__(self) -> None:
        """所有入口和下游请求都在内存中路由，不打开网络连接。"""
        self.calls: list[httpx.Request] = []
        self.responses: dict[str, httpx.Response] = {}
        self.overrides: dict[str, Callable[[httpx.Request], httpx.Response]] = {}
        self.transport = httpx.MockTransport(self.dispatch)
        self.client = httpx.AsyncClient(transport=self.transport, base_url=URLS["gateway"])

    async def dispatch(self, request: httpx.Request) -> httpx.Response:
        """按配置的服务地址转到真实 ASGI 入口，拒绝预期之外的目的地址。"""
        self.calls.append(request)
        name = request.url.host.split(".")[0]
        assert str(request.url) == URLS[name] + request.url.path
        if name in self.overrides:
            response = self.overrides[name](request)
        else:
            transport = httpx.ASGITransport(app=APPS[name])
            response = await transport.handle_async_request(request)
        self.responses[name] = response
        return response


@pytest_asyncio.fixture
async def lab(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[Lab]:
    """使用各服务自己的生命周期和 HTTP 客户端，仅替换网络传输层。"""
    instance = Lab()
    monkeypatch.setenv("ORDER_URL", URLS["order"])
    monkeypatch.setenv("PAYMENT_URL", URLS["payment"])
    # 构造时注入传输，保留各服务的地址和超时，也避免反复创建真实 TLS 连接池。
    monkeypatch.setattr(
        httpx, "AsyncClient", partial(httpx.AsyncClient, transport=instance.transport)
    )
    async with (
        instance.client,
        payment.app.router.lifespan_context(payment.app),
        order.app.router.lifespan_context(order.app),
        gateway.app.router.lifespan_context(gateway.app),
    ):
        yield instance


@pytest.mark.parametrize("name", APPS)
async def test_health_is_local(lab: Lab, name: str) -> None:
    """各服务独立应答健康检查，不访问下游。"""
    response = await lab.client.get(f"{URLS[name]}/health")
    assert response.status_code == 200
    assert response.json() == {"status": "ok", "service": name}
    assert len(lab.calls) == 1


@pytest.mark.parametrize("incoming", [None, "bad id", "a", "a" * 128, "Pay_1.2:ok-7"])
async def test_checkout_propagates_receipt_and_request_id(lab: Lab, incoming: str | None) -> None:
    """贯穿三项服务，保留有效请求标识，缺失或非法时只在入口重新生成。"""
    headers = {} if incoming is None else {"X-Request-ID": incoming}
    payload = {"amount_cents": 1} if incoming is None else PURCHASE | {"currency": "USD"}
    response = await lab.client.post("/checkout", json=payload, headers=headers)

    assert [(call.method, call.url.path) for call in lab.calls] == [
        ("POST", "/checkout"),
        ("POST", "/orders"),
        ("POST", "/payments"),
    ]
    replies = [lab.responses[name] for name in APPS]
    assert [reply.status_code for reply in replies] == [200, 201, 200]
    request_id = response.headers["X-Request-ID"]
    assert re.fullmatch(r"[A-Za-z0-9._:-]{1,128}", request_id)
    if incoming and incoming != "bad id":
        assert request_id == incoming
    assert all(call.headers["X-Request-ID"] == request_id for call in lab.calls[1:])
    assert all(reply.headers["X-Request-ID"] == request_id for reply in replies)

    receipt = response.json()
    assert all(reply.json() == receipt for reply in replies)
    assert type(receipt["amount_cents"]) is int
    purchase = PURCHASE | payload
    assert json.loads(lab.calls[1].content) == purchase
    assert json.loads(lab.calls[2].content) == purchase | {"order_id": receipt["order_id"]}
    assert receipt == purchase | {
        "order_id": str(UUID(receipt["order_id"])),
        "payment_id": str(UUID(receipt["payment_id"])),
        "status": "paid",
    }


@pytest.mark.parametrize(
    "name,path", [("gateway", "/checkout"), ("order", "/orders"), ("payment", "/payments")]
)
async def test_validation_stops_at_the_entry(lab: Lab, name: str, path: str) -> None:
    """严格校验金额、币种和支付订单号，非法请求不能到达下游。"""
    valid = PURCHASE | ({"order_id": str(uuid4())} if name == "payment" else {})
    invalid = [
        {key: value for key, value in valid.items() if key != "amount_cents"},
        *(valid | {"amount_cents": value} for value in (0, -1, True, 1.0, "1")),
        *(valid | {"currency": value} for value in ("CN", "CNYX", "cny", "C1Y")),
        valid | {"extra": "unexpected"},
    ]
    if name == "payment":
        invalid.extend([PURCHASE, valid | {"order_id": "invalid"}])
    for body in invalid:
        response = await lab.client.post(
            URLS[name] + path, json=body, headers={"X-Request-ID": "bad-1"}
        )
        assert response.status_code == 422, body
        assert response.headers["X-Request-ID"] == "bad-1"
    assert len(lab.calls) == len(invalid)


def unavailable(request: httpx.Request) -> httpx.Response:
    """在发出 HTTP 请求的边界模拟目标服务停机。"""
    raise httpx.ConnectError("private-marker", request=request)


@pytest.mark.parametrize(
    "error,order_status,gateway_status,code",
    [
        (httpx.ConnectError, 503, 502, "downstream_unavailable"),
        (httpx.ConnectTimeout, 504, 504, "downstream_timeout"),
    ],
)
async def test_payment_outage_and_recovery(
    lab: Lab, error: type[httpx.RequestError], order_status: int, gateway_status: int, code: str
) -> None:
    """停机可能立即连接失败或等待至超时，两条路径都能在恢复后继续结账。"""

    def outage(request: httpx.Request) -> httpx.Response:
        """模拟连接 Payment 时遇到的两类网络错误。"""
        raise error("private-marker", request=request)

    lab.overrides["payment"] = outage
    response = await lab.client.post("/checkout", json=PURCHASE, headers={"X-Request-ID": "down"})
    assert lab.responses["order"].status_code == order_status
    assert lab.responses["order"].json() == {"detail": {"service": "payment", "code": code}}
    assert response.status_code == gateway_status
    assert response.json()["detail"] == {
        "service": "order",
        "code": "downstream_timeout" if gateway_status == 504 else "downstream_error",
    }
    for reply in lab.responses.values():
        assert reply.headers["X-Request-ID"] == "down"
        assert "private-marker" not in reply.text

    del lab.overrides["payment"]
    recovered = await lab.client.post("/checkout", json=PURCHASE)
    assert recovered.status_code == 200
    assert recovered.json()["status"] == "paid"


def paid(request: httpx.Request) -> dict[str, object]:
    """构造合法回执，支付请求携带的订单号应覆盖生成的订单号。"""
    return {
        "order_id": str(uuid4()),
        **json.loads(request.content),
        "payment_id": str(uuid4()),
        "status": "paid",
    }


@pytest.mark.parametrize(
    "fault,expected",
    [
        ("connect", 503),
        ("timeout", 504),
        ("protocol", 502),
        (504, 504),
        (503, 502),
        (400, 502),
        (302, 502),
        (200, 502),
    ],
)
async def test_downstream_failure(lab: Lab, fault: str | int, expected: int) -> None:
    """区分连接失败、超时、非成功状态和伪装成功的无效 JSON。"""

    def fail(request: httpx.Request) -> httpx.Response:
        """下游错误文本或异常原文不能回显到网关。"""
        if fault == "connect":
            return unavailable(request)
        if fault == "timeout":
            raise httpx.ReadTimeout("private-marker", request=request)
        if fault == "protocol":
            raise httpx.RemoteProtocolError("private-marker", request=request)
        assert isinstance(fault, int)
        if fault in (302, 400):
            # 即使正文恰好符合回执格式，非成功状态也不能被误判为支付成功。
            return httpx.Response(fault, json=paid(request))
        return httpx.Response(fault, text="private-marker")

    target = "order" if fault == "connect" else "payment"
    lab.overrides[target] = fail
    response = await lab.client.post("/checkout", json=PURCHASE)
    assert response.status_code == expected
    assert "private-marker" not in response.text
    if target == "payment":
        assert lab.responses["order"].status_code == expected
        assert "private-marker" not in lab.responses["order"].text


@pytest.mark.parametrize("target", ["order", "payment"])
async def test_rejects_inconsistent_downstream_receipt(lab: Lab, target: str) -> None:
    """逐一篡改返回字段，网关与订单都须校验下游回执，订单还须核对订单号。"""
    url = "/checkout" if target == "order" else URLS["order"] + "/orders"
    changes = [
        ("amount_cents", 2600),
        ("currency", "USD"),
        ("currency", None),
        ("status", "pending"),
        ("payment_id", "invalid"),
        ("order_id", str(uuid4()) if target == "payment" else "invalid"),
    ]

    def wrong_receipt(request: httpx.Request) -> httpx.Response:
        """保留其他合法字段，确保失败原因只来自被修改的一项。"""
        receipt = paid(request)
        if value is None:
            del receipt[field]
        else:
            receipt[field] = value
        return httpx.Response(201 if target == "order" else 200, json=receipt)

    lab.overrides[target] = wrong_receipt
    for field, value in changes:
        response = await lab.client.post(url, json=PURCHASE)
        assert response.status_code == 502, (field, value)
