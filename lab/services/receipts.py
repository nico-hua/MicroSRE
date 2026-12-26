"""用 Redis 按订单号保存一天内的模拟支付回执。"""

import asyncio
import os
import re
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from pydantic import ValidationError
from redis.asyncio import Redis
from redis.asyncio.retry import Retry
from redis.backoff import NoBackoff
from redis.exceptions import RedisError
from redis.exceptions import TimeoutError as RedisTimeoutError

from lab.services.models import DependencyError, PaymentResult, ReceiptStore


class RedisReceipts:
    """在同一订单的并发请求中只保存首份回执。"""

    def __init__(self, client: Redis) -> None:
        """复用支付服务启动时创建的异步客户端。"""
        self._client = client

    async def save_or_get(self, receipt: PaymentResult) -> PaymentResult:
        """返回首份回执，已有记录损坏或订单号不匹配时拒绝支付。"""
        try:
            # Redis 7 的 SET NX GET 原子地返回旧值。命中时不写入，也不刷新过期时间。
            async with asyncio.timeout(2):
                previous = await self._client.set(
                    f"payment:{receipt.order_id}",
                    receipt.model_dump_json(),
                    ex=86400,
                    nx=True,
                    get=True,
                )
            if previous is None:
                return receipt
            existing = PaymentResult.model_validate_json(previous)
        except (RedisTimeoutError, TimeoutError):
            raise DependencyError("redis", timeout=True) from None
        except (RedisError, OSError, ValidationError):
            raise DependencyError("redis", timeout=False) from None
        if existing.order_id != receipt.order_id:
            raise DependencyError("redis", timeout=False) from None
        return existing


@asynccontextmanager
async def open_receipts() -> AsyncIterator[ReceiptStore]:
    """启动时检查 Redis 地址，按需连接，退出时释放整个连接池。"""
    host = os.getenv("REDIS_HOST", "redis")
    port = os.getenv("REDIS_PORT", "6379")
    if not re.fullmatch(r"[A-Za-z0-9._:-]+", host):
        raise ValueError("REDIS_HOST 必须是主机名或 IP 地址")
    if not re.fullmatch(r"[0-9]{1,5}", port) or not 1 <= int(port) <= 65535:
        raise ValueError("REDIS_PORT 必须是 1 至 65535 的整数")
    async with Redis(
        host=host,
        port=int(port),
        socket_connect_timeout=1,
        socket_timeout=1,
        retry=Retry(NoBackoff(), 0),
    ) as client:
        yield RedisReceipts(client)
