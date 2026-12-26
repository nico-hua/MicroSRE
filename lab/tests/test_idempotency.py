"""验证跨服务的订单状态、并发幂等、错误传播与手动恢复。"""

import asyncio
import json
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import httpx
import pytest

from lab.services.models import DependencyError, PaymentResult
from lab.tests.fakes import PURCHASE, URLS, Lab

pytestmark = pytest.mark.asyncio

KEY = {"Idempotency-Key": "checkout-private-marker"}


async def test_replay_and_query(lab: Lab, caplog: pytest.LogCaptureFixture) -> None:
    """同键命中已付款记录时直接返回，订单查询不泄露幂等键。"""
    first = await lab.client.post("/checkout", json=PURCHASE, headers=KEY)
    assert first.status_code == 200
    oid = first.json()["order_id"]
    assert first.headers["X-Order-ID"] == oid
    assert lab.calls[1].headers["Idempotency-Key"] == KEY["Idempotency-Key"]
    assert "Idempotency-Key" not in lab.calls[2].headers
    again = await lab.client.post("/checkout", json={"amount_cents": 2599}, headers=KEY)
    assert first.json() == again.json()
    assert first.headers["X-Request-ID"] != again.headers["X-Request-ID"]
    lookup = await lab.client.get(f"/orders/{oid}", headers={"X-Request-ID": "lookup"})
    assert lookup.status_code == 200
    assert lab.calls[-1].headers["X-Request-ID"] == "lookup"
    assert lookup.json().items() >= first.json().items()
    assert lookup.json()["updated_at"] >= lookup.json()["created_at"]
    assert "idempotency_key" not in lookup.json()
    assert (await lab.client.get(f"/orders/{uuid4()}")).status_code == 404
    assert (await lab.client.get("/orders/bad")).status_code == 422
    for change in ({"currency": "USD"}, {"amount_cents": 1}):
        result = await lab.client.post("/checkout", json=PURCHASE | change, headers=KEY)
        assert result.status_code == 409
        assert result.json()["detail"]["code"] == "idempotency_conflict"
    assert sum(call.url.path == "/payments" for call in lab.calls) == 1
    assert len(lab.orders.rows) == 1
    assert "private-marker" not in caplog.text


async def test_request_id_is_not_an_idempotency_key(lab: Lab) -> None:
    """缺省幂等键时，即使用相同日志标识也产生两笔不同的订单。"""
    headers = {"X-Request-ID": "same"}
    a = await lab.client.post("/checkout", json=PURCHASE, headers=headers)
    b = await lab.client.post("/checkout", json=PURCHASE, headers=headers)
    assert a.json()["order_id"] != b.json()["order_id"]
    assert a.json()["payment_id"] != b.json()["payment_id"]


@pytest.mark.parametrize("key", ["", "a b", "x" * 129])
async def test_invalid_idempotency_key(lab: Lab, key: str) -> None:
    """非法键不得被静默当成一次新购买。"""
    result = await lab.client.post("/checkout", json=PURCHASE, headers={"Idempotency-Key": key})
    assert result.status_code == 422
    assert not lab.orders.rows


async def test_duplicate_headers_rejected(lab: Lab) -> None:
    """多个幂等键有歧义，即使都合法也不能选取其中一个。"""
    headers = [("Idempotency-Key", "key-a"), ("Idempotency-Key", "key-b")]
    result = await lab.client.post("/checkout", json=PURCHASE, headers=headers)
    assert result.status_code == 422 and len(lab.calls) == 1


async def test_query_rejects_invalid_downstream_order(lab: Lab) -> None:
    """查单时核对状态、支付号和订单号，不能将别人的订单当作本单。"""
    result = await lab.client.post("/checkout", json=PURCHASE)
    url = "/orders/" + result.json()["order_id"]
    original = (await lab.client.get(url)).json()
    for change in ({"order_id": str(uuid4())}, {"status": "pending"}, {"payment_id": None}):
        altered = original | change
        lab.overrides["order"] = lambda _: httpx.Response(200, json=altered)
        assert (await lab.client.get(url)).status_code == 502


async def test_order_header_is_validated(lab: Lab) -> None:
    """下游错误响应携带的任意文本不能冒充订单号进入响应头和日志。"""
    lab.overrides["order"] = lambda _: httpx.Response(504, headers={"X-Order-ID": "bad-id"})
    response = await lab.client.post("/checkout", json=PURCHASE)
    assert "X-Order-ID" not in response.headers and response.status_code == 502


async def test_concurrent_payment(lab: Lab, monkeypatch: pytest.MonkeyPatch) -> None:
    """让两个请求都到达 Payment，再写回执，核对订单已经可查且尚未支付。"""
    ready = asyncio.Barrier(2)
    original = lab.receipts.save_or_get

    async def overlap(receipt: PaymentResult) -> PaymentResult:
        """在两次并发支付之间确认 pending 已提交。"""
        snapshot = await lab.client.get(f"/orders/{receipt.order_id}")
        assert snapshot.json()["status"] == "pending" and snapshot.json()["payment_id"] is None
        await asyncio.wait_for(ready.wait(), timeout=3)
        return await original(receipt)

    monkeypatch.setattr(lab.receipts, "save_or_get", overlap)
    a, b = await asyncio.gather(
        *(lab.client.post("/checkout", json=PURCHASE, headers=KEY) for _ in range(2))
    )
    assert a.status_code == b.status_code == 200 and a.json() == b.json()
    assert len(lab.orders.rows) == len(lab.receipts.rows) == 1


async def test_payment_replay_and_conflict(lab: Lab) -> None:
    """相同订单号只认第一份回执，金额或币种冲突不会覆盖它。"""
    url = URLS["payment"] + "/payments"
    body = PURCHASE | {"order_id": str(uuid4())}
    replies = await asyncio.gather(*(lab.client.post(url, json=body) for _ in range(5)))
    assert all(r.status_code == 200 and r.json() == replies[0].json() for r in replies)
    for change in ({"amount_cents": 1}, {"currency": "USD"}):
        assert (await lab.client.post(url, json=body | change)).status_code == 409
    assert (await lab.client.post(url, json=body)).json() == replies[0].json()


async def test_payment_conflict_is_terminal(lab: Lab) -> None:
    """付款明确冲突才进入 failed；同键重放不得再次付款。"""
    lab.overrides["payment"] = lambda _: httpx.Response(409, text="private-marker")
    for _ in range(2):
        result = await lab.client.post("/checkout", json=PURCHASE, headers=KEY)
        assert result.status_code == 409 and "private-marker" not in result.text
        assert result.json()["detail"]["code"] == "payment_failed"
    (row,) = lab.orders.rows.values()
    assert row.status == "failed" and row.payment_id is None
    assert sum(call.url.path == "/payments" for call in lab.calls) == 1


@pytest.mark.parametrize("timeout", [False, True])
@pytest.mark.parametrize("dependency", ["postgresql", "redis"])
async def test_dependency_failure(
    lab: Lab,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    dependency: str,
    timeout: bool,
) -> None:
    """初写失败不调用支付，回执写失败保留 pending，日志区分故障来源。"""
    db = dependency == "postgresql"
    error = DependencyError("postgresql" if db else "redis", timeout=timeout)
    with monkeypatch.context() as patch:
        patch.setattr(
            lab.orders if db else lab.receipts,
            "create_or_get" if db else "save_or_get",
            AsyncMock(side_effect=error),
        )
        result = await lab.client.post("/checkout", json=PURCHASE, headers=KEY)
    assert result.status_code == (504 if timeout else 502)
    failed = lab.responses["order" if db else "payment"]
    assert failed.status_code == (504 if timeout else 503)
    code = "dependency_timeout" if timeout else "dependency_unavailable"
    assert failed.json()["detail"] == {"service": dependency, "code": code}
    records = [json.loads(r.getMessage()) for r in caplog.records if r.name == "lab.requests"]
    assert any(r.get("dependency") == dependency and r.get("error_code") == code for r in records)
    assert "private-marker" not in caplog.text
    assert not lab.receipts.rows
    if db:
        assert "payment" not in lab.responses and not lab.orders.rows
    else:
        order_id = UUID(result.headers["X-Order-ID"])
        assert lab.orders.rows[order_id].status == "pending"
        assert all(r["order_id"] == str(order_id) for r in records)
    recovered = await lab.client.post("/checkout", json=PURCHASE, headers=KEY)
    assert recovered.status_code == 200 and len(lab.orders.rows) == 1


async def test_paid_write_failure_reconciles_on_manual_replay(
    lab: Lab, monkeypatch: pytest.MonkeyPatch
) -> None:
    """支付完成但订单更新失败时，手动重放仍使用原支付号。"""
    with monkeypatch.context() as patch:
        patch.setattr(lab.orders, "finish", AsyncMock(side_effect=DependencyError("postgresql")))
        failed = await lab.client.post("/checkout", json=PURCHASE, headers=KEY)
    assert failed.status_code == 502
    oid = UUID(failed.headers["X-Order-ID"])
    assert lab.orders.rows[oid].status == "pending"
    original = lab.receipts.rows[oid]
    replay = await lab.client.post("/checkout", json=PURCHASE, headers=KEY)
    assert replay.json() == original.model_dump(mode="json")
    assert lab.orders.rows[oid].status == "paid"
