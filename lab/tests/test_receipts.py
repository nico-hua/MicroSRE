"""离线检查支付回执的 Redis 命令、错误边界和连接生命周期。"""

from asyncio import CancelledError
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import pytest
from redis.asyncio import Redis
from redis.exceptions import ConnectionError as RedisConnectionError
from redis.exceptions import ResponseError
from redis.exceptions import TimeoutError as RedisTimeoutError

from lab.services import receipts
from lab.services.models import DependencyError, PaymentResult

pytestmark = pytest.mark.asyncio


@pytest.fixture
def command(monkeypatch: pytest.MonkeyPatch) -> AsyncMock:
    """保留驱动的命令构造逻辑，在申请连接之前截获全部命令。"""
    monkeypatch.delenv("REDIS_HOST", raising=False)
    monkeypatch.delenv("REDIS_PORT", raising=False)
    execute = AsyncMock()
    monkeypatch.setattr(Redis, "execute_command", execute)
    return execute


@pytest.fixture
def receipt() -> PaymentResult:
    """生成一次模拟支付的完整回执。"""
    return PaymentResult(
        order_id=uuid4(), payment_id=uuid4(), amount_cents=2599, currency="CNY", status="paid"
    )


async def test_atomic_first_write_and_replay(command: AsyncMock, receipt: PaymentResult) -> None:
    """同一订单只在首次写入时设置一天的有效期，重放不覆盖旧回执或续期。"""
    retry = receipt.model_copy(update={"payment_id": uuid4(), "amount_cents": 1})
    command.side_effect = [None, receipt.model_dump_json().encode()]
    async with receipts.open_receipts() as store:
        assert await store.save_or_get(receipt) == receipt
        # 金额冲突由支付路由处理，存储必须返回原始回执。
        assert await store.save_or_get(retry) == receipt

    assert command.await_count == 2
    for call, candidate in zip(command.await_args_list, (receipt, retry), strict=True):
        action, key, value, *options = call.args
        assert action == "SET" and key == f"payment:{receipt.order_id}"
        assert PaymentResult.model_validate_json(value) == candidate
        assert options == ["EX", 86400, "NX", "GET"]
        assert call.kwargs["get"] is True


@pytest.mark.parametrize(
    "failure,timeout",
    [
        (RedisTimeoutError("private-marker"), True),
        (TimeoutError("private-marker"), True),
        (RedisConnectionError("private-marker"), False),
        (ResponseError("private-marker"), False),
        (b"private-marker", False),
        (b"", False),
    ],
)
async def test_redis_failure_is_sanitized_and_recoverable(
    command: AsyncMock, receipt: PaymentResult, failure: Exception | bytes, timeout: bool
) -> None:
    """超时与其他错误可区分，不回显底层异常或损坏的数据，也不重放写请求。"""
    command.side_effect = [failure, None]
    async with receipts.open_receipts() as store:
        with pytest.raises(DependencyError) as caught:
            await store.save_or_get(receipt)
        assert caught.value.dependency == "redis" and caught.value.timeout is timeout
        assert "private-marker" not in str(caught.value)
        assert caught.value.__suppress_context__
        assert command.await_count == 1
        assert await store.save_or_get(receipt) == receipt


async def test_cached_receipt_must_match_order(command: AsyncMock, receipt: PaymentResult) -> None:
    """合法 JSON 中的订单号也须与键一致，错配时不能返回或重新写入。"""
    other = receipt.model_copy(update={"order_id": uuid4()})
    command.return_value = other.model_dump_json().encode()
    async with receipts.open_receipts() as store:
        with pytest.raises(DependencyError) as caught:
            await store.save_or_get(receipt)
    assert caught.value.dependency == "redis" and not caught.value.timeout
    command.assert_awaited_once()


async def test_client_lifetime_and_limits(
    monkeypatch: pytest.MonkeyPatch, command: AsyncMock, receipt: PaymentResult
) -> None:
    """按服务生命周期复用连接池，取消请求时仍可关闭，驱动不能自动重试。"""
    monkeypatch.setenv("REDIS_HOST", "cache.invalid")
    monkeypatch.setenv("REDIS_PORT", "6380")
    factory, close = Mock(wraps=Redis), AsyncMock()
    monkeypatch.setattr(receipts, "Redis", factory)
    monkeypatch.setattr(Redis, "aclose", close)
    command.side_effect = [None, CancelledError()]
    with pytest.raises(CancelledError):
        async with receipts.open_receipts() as store:
            await store.save_or_get(receipt)
            close.assert_not_awaited()
            await store.save_or_get(receipt)
    close.assert_awaited_once()
    factory.assert_called_once()
    options = factory.call_args.kwargs
    assert options["host"] == "cache.invalid" and options["port"] == 6380
    assert 0 < options["socket_connect_timeout"] < 3
    assert 0 < options["socket_timeout"] < 3
    assert options["retry"].get_retries() == 0


@pytest.mark.parametrize(
    "name,value",
    [
        ("REDIS_HOST", "redis://user:private-marker@host"),
        ("REDIS_PORT", "private-marker"),
        ("REDIS_PORT", "0"),
        ("REDIS_PORT", "65536"),
    ],
)
async def test_bad_address_fails_before_use(
    command: AsyncMock, monkeypatch: pytest.MonkeyPatch, name: str, value: str
) -> None:
    """启动时只报告有误的配置项，不回显地址、凭据或端口原文。"""
    monkeypatch.setenv(name, value)
    with pytest.raises(ValueError, match=name) as caught:
        async with receipts.open_receipts():
            pytest.fail("不应接受非法 Redis 配置")
    assert "private-marker" not in str(caught.value)
    command.assert_not_awaited()
