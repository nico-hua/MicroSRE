"""离线验证流量请求、回执校验及每次运行的订单池。"""

import json
from uuid import UUID, uuid4

import httpx
import pytest

from lab.traffic.workload import RequestPlan, Workload


def paid(plan: RequestPlan) -> dict[str, object]:
    """构造与结账金额一致的成功回执。"""
    return {
        "order_id": str(uuid4()),
        "payment_id": str(uuid4()),
        "amount_cents": plan.amount_cents,
        "currency": "CNY",
        "status": "paid",
    }


@pytest.mark.asyncio
async def test_request_headers_and_endpoints() -> None:
    """空池中并发计划均为独立结账，成功后才能查询，且不会跟随重定向。"""
    workload = Workload(seed=7, query_ratio=1.0)
    first, second = workload.next_request(), workload.next_request()
    assert first.endpoint == second.endpoint == "checkout"
    receipt = paid(first)
    calls: list[httpx.Request] = []

    def respond(request: httpx.Request) -> httpx.Response:
        """记录真实发送的请求，第二次故意返回重定向。"""
        calls.append(request)
        if len(calls) == 2:
            return httpx.Response(307, headers={"Location": "/should-not-follow"})
        return httpx.Response(
            200, json=receipt, headers={"X-Request-ID": request.headers["X-Request-ID"]}
        )

    async with httpx.AsyncClient(
        base_url="http://gateway.invalid",
        transport=httpx.MockTransport(respond),
        follow_redirects=True,
    ) as client:
        assert workload.accept(first, await first.send(client))
        assert (await second.send(client)).status_code == 307
        query = workload.next_request()
        assert query.endpoint == "query"
        assert workload.accept(query, await query.send(client))

    assert [req.headers["X-Request-ID"] for req in calls] == [
        f"traffic-{workload.run_id}-{i}" for i in range(1, 4)
    ]
    assert UUID(workload.run_id).version == 4 and len(workload.run_id) == 32
    for req, plan in zip(calls[:2], [first, second], strict=True):
        assert req.method == "POST" and req.url.path == "/checkout"
        assert json.loads(req.content) == {"amount_cents": plan.amount_cents, "currency": "CNY"}
        assert UUID(req.headers["Idempotency-Key"]).version == 4
    assert calls[0].headers["Idempotency-Key"] != calls[1].headers["Idempotency-Key"]
    assert calls[2].method == "GET" and calls[2].url.path == f"/orders/{receipt['order_id']}"
    assert not calls[2].content and "Idempotency-Key" not in calls[2].headers


def test_invalid_checkout_does_not_seed_query_pool(capsys: pytest.CaptureFixture[str]) -> None:
    """非预期状态、损坏数据、金额类型错误或标识不符时均拒绝入池。"""
    workload = Workload(seed=1, query_ratio=1.0)
    plan = RequestPlan(request_id="test", amount_cents=1)
    valid = paid(plan)
    responses = [
        httpx.Response(201, json=valid),
        httpx.Response(200, content=b"private-marker"),
        httpx.Response(200, content=b"\xff"),
        httpx.Response(200, json=[]),
        httpx.Response(200, json={}),
        httpx.Response(200, json=valid, headers={"X-Request-ID": "other"}),
        httpx.Response(200, json=valid, headers={"X-Order-ID": str(uuid4())}),
    ]
    changes: list[dict[str, object]] = [
        {"amount_cents": True},
        {"amount_cents": 1.0},
        {"amount_cents": 2},
        {"currency": "USD"},
        {"status": "pending"},
        {"order_id": "private-marker"},
        {"payment_id": None},
        {"payment_id": 7},
    ]
    for change in changes:
        responses.append(httpx.Response(200, json=valid | change))
    for response in responses:
        assert not workload.accept(plan, response)
    assert workload.next_request().endpoint == "checkout"
    assert "private-marker" not in str(capsys.readouterr())


def test_query_matches_original_receipt() -> None:
    """查单核对完整的支付信息，不依赖时间戳，也不把查单结果当作新订单。"""
    workload = Workload(seed=2, query_ratio=1.0)
    checkout = workload.next_request()
    receipt = paid(checkout)
    headers = {"X-Order-ID": str(receipt["order_id"])}
    assert workload.accept(checkout, httpx.Response(200, json=receipt, headers=headers))
    query = workload.next_request()
    for field in ("order_id", "payment_id"):
        assert not workload.accept(query, httpx.Response(200, json=receipt | {field: str(uuid4())}))
    assert workload.accept(query, httpx.Response(200, json=receipt | {"created_at": "unused"}))
    assert len(workload._receipts) == 1


def test_seed_is_independent_of_completion_timing() -> None:
    """首单回执早晚只影响空池时的回退，不改变之后的随机选择与金额。"""
    early, late = Workload(42, 0.5), Workload(42, 0.5)
    assert early.run_id != late.run_id
    first, delayed = early.next_request(), late.next_request()
    response = httpx.Response(200, json=paid(first))
    assert early.accept(first, response)
    for _ in range(10):
        early.next_request()
        assert late.next_request().endpoint == "checkout"
    assert late.accept(delayed, response)
    endpoints = set()
    for _ in range(30):
        a, b = early.next_request(), late.next_request()
        assert (a.endpoint, a.amount_cents) == (b.endpoint, b.amount_cents)
        assert 1 <= a.amount_cents <= 100000
        endpoints.add(a.endpoint)
    assert endpoints == {"checkout", "query"}


def test_only_the_latest_1024_successful_checkouts_are_retained() -> None:
    """连续结账时按成功先后淘汰最旧的订单。"""
    workload = Workload(12, 0.0)
    ids = []
    for _ in range(1025):
        plan = workload.next_request()
        assert plan.endpoint == "checkout"
        result = paid(plan)
        assert workload.accept(plan, httpx.Response(200, json=result))
        ids.append(result["order_id"])
    assert [str(receipt.order_id) for receipt in workload._receipts] == ids[1:]
