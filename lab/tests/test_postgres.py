"""替换 asyncpg 连接池，离线验证订单存储的参数、并发分支和错误边界。"""

from asyncio import CancelledError
from datetime import UTC, datetime
from unittest.mock import AsyncMock
from uuid import uuid4

import asyncpg
import pytest

from lab.services.models import CheckoutRequest, DependencyError, OrderRecord
from lab.services.postgres import open_orders

pytestmark = pytest.mark.asyncio


@pytest.fixture
def pool(monkeypatch: pytest.MonkeyPatch) -> AsyncMock:
    """只替换数据库边界，保留存储的真实生命周期。"""
    monkeypatch.setenv("PGHOST", "db.invalid")
    monkeypatch.setenv("PGPORT", "5433")
    pool = AsyncMock()
    monkeypatch.setattr(asyncpg, "create_pool", AsyncMock(return_value=pool))
    return pool


@pytest.fixture
def order() -> OrderRecord:
    """金额超过 32 位整数范围，仍应按整数分原样传递。"""
    now = datetime.now(UTC)
    return OrderRecord(
        order_id=uuid4(),
        amount_cents=2**31,
        currency="CNY",
        status="pending",
        payment_id=None,
        created_at=now,
        updated_at=now,
    )


async def test_create_without_key_and_lookup_missing(pool: AsyncMock, order: OrderRecord) -> None:
    """无幂等键时传入 SQL NULL，查询不存在的订单返回空。"""
    pool.fetchrow.side_effect = [order.model_dump(), None]
    async with open_orders() as store:
        assert (
            await store.create_or_get(CheckoutRequest(amount_cents=order.amount_cents), None)
            == order
        )
        assert await store.get(order.order_id) is None
    create, lookup = pool.fetchrow.await_args_list
    assert create.args[1:] == (order.amount_cents, order.currency, None)
    assert lookup.args[1:] == (order.order_id,)
    pool.close.assert_awaited_once()


async def test_conflict_returns_original_purchase(pool: AsyncMock, order: OrderRecord) -> None:
    """另一请求抢先插入同键订单时，交还原始金额与币种供服务层比对。"""
    pool.fetchrow.side_effect = [None, order.model_dump()]
    body = CheckoutRequest(amount_cents=1, currency="USD")
    key = "duplicate-order"
    async with open_orders() as store:
        assert await store.create_or_get(body, key) == order
    create, lookup = pool.fetchrow.await_args_list
    assert "ON CONFLICT (idempotency_key) DO NOTHING" in create.args[0]
    assert create.args[1:] == (1, "USD", key)
    assert lookup.args[1:] == (key,)
    assert key not in create.args[0] and key not in lookup.args[0]


@pytest.mark.parametrize("paid", [True, False])
async def test_finish_only_pending_orders(pool: AsyncMock, order: OrderRecord, paid: bool) -> None:
    """成功和失败都只允许从 pending 转移一次。"""
    payment_id = uuid4() if paid else None
    status = "paid" if paid else "failed"
    saved = order.model_copy(update={"status": status, "payment_id": payment_id})
    pool.fetchrow.return_value = saved.model_dump()
    async with open_orders() as store:
        assert await store.finish(order.order_id, payment_id) == saved
    pool.fetchrow.assert_awaited_once()
    query, *args = pool.fetchrow.await_args.args
    assert "WHERE order_id = $1 AND status = 'pending'" in query
    assert args == [order.order_id, status, payment_id]


async def test_finish_returns_winning_result(pool: AsyncMock, order: OrderRecord) -> None:
    """失败通知晚于成功落库时，以数据库中的支付凭据为准。"""
    paid = order.model_copy(update={"status": "paid", "payment_id": uuid4()})
    pool.fetchrow.side_effect = [None, paid.model_dump()]
    async with open_orders() as store:
        assert await store.finish(order.order_id, None) == paid
    update, lookup = pool.fetchrow.await_args_list
    assert update.args[1:] == (order.order_id, "failed", None)
    assert lookup.args[1:] == (order.order_id,)


async def test_missing_or_corrupt_write_result(pool: AsyncMock, order: OrderRecord) -> None:
    """碰到丢失或不合法的落库结果时，不能依据传入参数假定支付成功。"""
    pool.fetchrow.side_effect = [None, None, order.model_dump() | {"status": "private-marker"}]
    async with open_orders() as store:
        with pytest.raises(DependencyError):
            await store.finish(order.order_id, uuid4())
        with pytest.raises(DependencyError) as caught:
            await store.get(order.order_id)
    assert not caught.value.timeout
    assert "private-marker" not in str(caught.value)


async def test_insert_cannot_confirm_order(pool: AsyncMock) -> None:
    """插入未返回结果且无法读取原单时，不凭空创建订单号。"""
    pool.fetchrow.return_value = None
    async with open_orders() as store:
        with pytest.raises(DependencyError, match="postgresql"):
            await store.create_or_get(CheckoutRequest(amount_cents=1), "missing-order")


@pytest.mark.parametrize(
    "failure", [TimeoutError, OSError, asyncpg.PostgresError, asyncpg.InterfaceError]
)
async def test_query_error_is_sanitized(pool: AsyncMock, failure: type[Exception]) -> None:
    """驱动异常不泄露连接信息，不重放失败的写入。"""
    pool.fetchrow.side_effect = failure("private-marker")
    async with open_orders() as store:
        with pytest.raises(DependencyError) as caught:
            await store.create_or_get(CheckoutRequest(amount_cents=1), None)
    assert caught.value.dependency == "postgresql"
    assert caught.value.timeout is (failure is TimeoutError)
    assert "private-marker" not in str(caught.value)
    assert caught.value.__suppress_context__
    pool.fetchrow.assert_awaited_once()


async def test_caller_error_closes_pool_without_reclassification(pool: AsyncMock) -> None:
    """调用方自身的超时不能误报为数据库超时。"""
    with pytest.raises(TimeoutError, match="caller"):
        async with open_orders():
            raise TimeoutError("caller")
    pool.close.assert_awaited_once()


async def test_pool_limits_and_cancellation(
    pool: AsyncMock, monkeypatch: pytest.MonkeyPatch
) -> None:
    """等待连接和执行均有时限，取消直接传播且连接池得到释放。"""
    factory = AsyncMock(return_value=pool)
    monkeypatch.setattr(asyncpg, "create_pool", factory)
    pool.fetchrow.side_effect = CancelledError()
    with pytest.raises(CancelledError):
        async with open_orders() as store:
            await store.get(uuid4())
    factory.assert_awaited_once()
    assert factory.await_args is not None
    settings = factory.await_args.kwargs
    assert settings["host"] == "db.invalid" and settings["port"] == 5433
    assert settings["min_size"] == 0
    assert 0 < settings["timeout"] < 3
    assert 0 < settings["command_timeout"] < 3
    pool.close.assert_awaited_once()


@pytest.mark.parametrize(
    "name,value",
    [("PGHOST", "user:private-marker@db"), ("PGPORT", "private-marker"), ("PGPORT", "65536")],
)
async def test_invalid_address_does_not_leak(
    pool: AsyncMock, monkeypatch: pytest.MonkeyPatch, name: str, value: str
) -> None:
    """非法连接地址在使用前被拒绝，原始输入不会写进异常。"""
    monkeypatch.setenv(name, value)
    with pytest.raises(DependencyError) as caught:
        async with open_orders():
            pytest.fail("不应接受非法数据库地址")
    assert caught.value.dependency == "postgresql" and not caught.value.timeout
    assert "private-marker" not in str(caught.value)
    pool.fetchrow.assert_not_awaited()
