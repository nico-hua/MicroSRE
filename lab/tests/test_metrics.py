"""从真实 ASGI 响应解析 Prometheus 样本，离线验证指标与业务调用的对应关系。"""

import asyncio
from unittest.mock import AsyncMock
from uuid import uuid4

import httpx
import pytest
from prometheus_client.parser import text_string_to_metric_families
from prometheus_client.samples import Sample

from lab.services import common, gateway
from lab.services.models import DependencyError, PaymentResult
from lab.tests.fakes import APPS, PURCHASE, URLS, Lab

pytestmark = pytest.mark.asyncio

REQUESTS = "microsre_http_requests_total"
DURATION = "microsre_http_request_duration_seconds"
IN_PROGRESS = "microsre_http_requests_in_progress"
DEPENDENCIES = "microsre_dependency_errors_total"


async def scrape(client: httpx.AsyncClient, service: str) -> list[Sample]:
    """像采集端一样读取公开接口，检查输出格式与请求标识透传。"""
    response = await client.get(
        URLS[service] + "/metrics", headers={"X-Request-ID": "scrape-private-marker"}
    )
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/plain")
    assert response.headers["X-Request-ID"] == "scrape-private-marker"
    assert "private-marker" not in response.text
    return [s for family in text_string_to_metric_families(response.text) for s in family.samples]


def series(samples: list[Sample], name: str) -> list[tuple[dict[str, str], float]]:
    """保留完整标签以发现多余维度和重复序列。"""
    return [(s.labels, s.value) for s in samples if s.name == name]


async def test_checkout_records_each_hop_once(lab: Lab) -> None:
    """同一笔结账在三个应用分别计数，抓取和健康检查不改变业务样本。"""
    headers = {"X-Request-ID": "request-private-marker", "Idempotency-Key": "key-private-marker"}
    result = await lab.client.post("/checkout", json=PURCHASE, headers=headers)
    assert result.status_code == 200
    for name, route, code in (
        ("gateway", "/checkout", "200"),
        ("order", "/orders", "201"),
        ("payment", "/payments", "200"),
    ):
        labels = {"service": name, "method": "POST", "route": route}
        samples = await scrape(lab.client, name)
        assert series(samples, REQUESTS) == [(labels | {"status_code": code}, 1)]
        assert series(samples, DURATION + "_count") == [(labels, 1)]
        assert series(samples, IN_PROGRESS) == [({"service": name}, 0)]
        assert not any(value for _, value in series(samples, DEPENDENCIES))
        for path in ("/health", "/docs", "/openapi.json", "/redoc"):
            assert (await lab.client.get(URLS[name] + path)).status_code == 200
        assert (await lab.client.get(URLS[name] + "/private-marker")).status_code == 404
        unsupported = await lab.client.request("CUSTOM-METHOD", URLS[name] + route)
        assert unsupported.status_code == 405
        assert await scrape(lab.client, name) == samples


async def test_histogram_measures_seconds_and_uses_cumulative_buckets(
    lab: Lab, monkeypatch: pytest.MonkeyPatch
) -> None:
    """用单跳校验错误固定计时边界，验证分桶、单位和样本总数。"""
    with monkeypatch.context() as patch:
        patch.setattr(common, "perf_counter", iter([100.0, 101.25]).__next__)
        assert (await lab.client.post("/checkout", json={})).status_code == 422
    samples = await scrape(lab.client, "gateway")
    labels = {"service": "gateway", "method": "POST", "route": "/checkout"}
    assert series(samples, REQUESTS) == [(labels | {"status_code": "422"}, 1)]
    assert series(samples, DURATION + "_sum") == [(labels, 1.25)]
    assert series(samples, DURATION + "_count") == [(labels, 1)]
    buckets = {}
    for tags, count in series(samples, DURATION + "_bucket"):
        assert tags == labels | {"le": tags["le"]}
        buckets[float(tags["le"])] = count
    assert {0.001, 1, 2, 3, 5, 10, float("inf")} <= buckets.keys()
    assert all(count == int(bound >= 1.25) for bound, count in buckets.items())


async def test_order_ids_are_aggregated_by_route_and_status(lab: Lab) -> None:
    """不同订单号共用路由模板，业务 404 和路径参数 422 分开计数。"""
    for _ in range(2):
        assert (await lab.client.get(f"/orders/{uuid4()}")).status_code == 404
    assert (await lab.client.get("/orders/private-marker")).status_code == 422
    samples = await scrape(lab.client, "gateway")
    labels = {"service": "gateway", "method": "GET", "route": "/orders/{order_id}"}
    assert series(samples, DURATION + "_count") == [(labels, 3)]
    counters = series(samples, REQUESTS)
    assert len(counters) == 2
    assert (labels | {"status_code": "404"}, 2) in counters
    assert (labels | {"status_code": "422"}, 1) in counters


async def test_business_conflict_is_not_a_database_error(lab: Lab) -> None:
    """同键换金额被 Order 拒绝，计入 HTTP 冲突但不增加依赖错误。"""
    headers = {"Idempotency-Key": "conflict-private-marker"}
    original = await lab.client.post("/checkout", json=PURCHASE, headers=headers)
    conflict = await lab.client.post("/checkout", json={"amount_cents": 1}, headers=headers)
    assert original.status_code == 200 and conflict.status_code == 409
    samples = await scrape(lab.client, "order")
    labels = {"service": "order", "method": "POST", "route": "/orders"}
    assert (labels | {"status_code": "409"}, 1) in series(samples, REQUESTS)
    assert series(samples, DURATION + "_count") == [(labels, 2)]
    assert not any(value for _, value in series(samples, DEPENDENCIES))


@pytest.mark.parametrize("timeout", [False, True])
@pytest.mark.parametrize("db", [False, True], ids=["redis", "postgresql"])
async def test_only_the_service_catching_dependency_error_counts_it(
    lab: Lab, monkeypatch: pytest.MonkeyPatch, db: bool, timeout: bool
) -> None:
    """支付故障经过 Order 时日志仍有 PostgreSQL 字段，不能误计为数据库故障。"""
    failure = DependencyError("postgresql" if db else "redis", timeout=timeout)
    monkeypatch.setattr(
        lab.orders if db else lab.receipts,
        "create_or_get" if db else "save_or_get",
        AsyncMock(side_effect=failure),
    )
    result = await lab.client.post("/checkout", json=PURCHASE)
    assert result.status_code == (504 if timeout else 502)
    origin = "order" if db else "payment"
    labels = {
        "service": origin,
        "dependency": failure.dependency,
        "error_code": "dependency_timeout" if timeout else "dependency_unavailable",
    }
    for name in APPS:
        samples = await scrape(lab.client, name)
        errors = [(tags, value) for tags, value in series(samples, DEPENDENCIES) if value]
        assert errors == ([(labels, 1)] if name == origin else [])
        assert series(samples, IN_PROGRESS) == [({"service": name}, 0)]
        if db and name == "payment":
            assert not series(samples, REQUESTS)
            continue
        (counter,) = series(samples, REQUESTS)
        expected = (504 if timeout else 503) if name == origin else result.status_code
        assert counter[0]["status_code"] == str(expected) and counter[1] == 1


async def test_gauge_tracks_overlapping_requests(lab: Lab, monkeypatch: pytest.MonkeyPatch) -> None:
    """两笔结账同时等待支付，抓取时三跳均在途，完成后全部归零。"""
    waiting = asyncio.Barrier(3)
    release = asyncio.Event()

    async def blocked(receipt: PaymentResult) -> PaymentResult:
        """保持支付请求在途，直到测试完成首次抓取。"""
        await waiting.wait()
        await release.wait()
        return receipt

    monkeypatch.setattr(lab.receipts, "save_or_get", blocked)
    async with asyncio.TaskGroup() as group:
        for _ in range(2):
            group.create_task(lab.client.post("/checkout", json=PURCHASE))
        await asyncio.wait_for(waiting.wait(), timeout=3)
        for name in APPS:
            samples = await scrape(lab.client, name)
            assert series(samples, IN_PROGRESS) == [({"service": name}, 2)]
            assert not series(samples, REQUESTS)
        release.set()
    for name in APPS:
        samples = await scrape(lab.client, name)
        assert series(samples, IN_PROGRESS) == [({"service": name}, 0)]
        assert sum(value for _, value in series(samples, REQUESTS)) == 2


async def test_unhandled_exception_restores_gauge(
    lab: Lab, monkeypatch: pytest.MonkeyPatch
) -> None:
    """未捕获异常仍向上传递，按 500 记一次，不能归因为 Redis 错误。"""
    monkeypatch.setattr(
        lab.receipts, "save_or_get", AsyncMock(side_effect=RuntimeError("private-marker"))
    )
    with pytest.raises(RuntimeError, match="private-marker"):
        await lab.client.post(
            URLS["payment"] + "/payments", json=PURCHASE | {"order_id": str(uuid4())}
        )
    samples = await scrape(lab.client, "payment")
    labels = {"service": "payment", "method": "POST", "route": "/payments"}
    assert series(samples, REQUESTS) == [(labels | {"status_code": "500"}, 1)]
    assert series(samples, DURATION + "_count") == [(labels, 1)]
    assert series(samples, IN_PROGRESS) == [({"service": "payment"}, 0)]
    assert not any(value for _, value in series(samples, DEPENDENCIES))


async def test_same_service_instances_are_isolated(lab: Lab) -> None:
    """同名应用的标签完全一致，也不能共享注册表或把原始查询串写入指标。"""
    app = gateway.create_app()
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app)) as other:
        result = await other.post(URLS["gateway"] + "/checkout?token=private-marker", json={})
        assert result.status_code == 422
        assert len(series(await scrape(other, "gateway"), REQUESTS)) == 1
        assert not series(await scrape(lab.client, "gateway"), REQUESTS)
