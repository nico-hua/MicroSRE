"""订单服务的 PostgreSQL 存储，每条 SQL 独立提交，不跨支付请求持有事务。"""

import asyncio
import os
import re
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from uuid import UUID

import asyncpg

from lab.services.models import CheckoutRequest, DependencyError, OrderRecord, OrderStore

_TIMEOUT_SECONDS = 1.0
_COLUMNS = "order_id, amount_cents, currency, status, payment_id, created_at, updated_at"


@asynccontextmanager
async def _database_call() -> AsyncIterator[None]:
    """连同等待可用连接一起计时，对外只保留依赖名称与超时分类。"""
    try:
        async with asyncio.timeout(_TIMEOUT_SECONDS):
            yield
    except TimeoutError:
        raise DependencyError("postgresql", timeout=True) from None
    except (
        asyncpg.PostgresError,
        asyncpg.InterfaceError,
        asyncpg.InternalClientError,
        OSError,
        ValueError,
    ):
        raise DependencyError("postgresql") from None


class PostgresOrderStore:
    """用唯一约束去重，用条件更新保护订单终态。"""

    def __init__(self, pool: asyncpg.Pool) -> None:
        """复用订单服务进程内的连接池。"""
        self._pool = pool

    async def _fetch(self, query: str, *args: object) -> OrderRecord | None:
        """只解析公开订单字段，幂等键始终留在数据库内。"""
        row = await self._pool.fetchrow(query, *args)
        return OrderRecord.model_validate(dict(row)) if row is not None else None

    async def create_or_get(self, body: CheckoutRequest, key: str | None) -> OrderRecord:
        """创建待支付订单，遇到同键请求时返回原订单供调用方核对金额和币种。"""
        async with _database_call():
            order = await self._fetch(
                f"""
                INSERT INTO orders (amount_cents, currency, idempotency_key)
                VALUES ($1, $2, $3)
                ON CONFLICT (idempotency_key) DO NOTHING
                RETURNING {_COLUMNS}
                """,
                body.amount_cents,
                body.currency,
                key,
            )
            if order is None and key is not None:
                # 并发插入时，原语句的快照可能看不到刚提交的冲突行，另起查询读取。
                order = await self._fetch(
                    f"SELECT {_COLUMNS} FROM orders WHERE idempotency_key = $1", key
                )
            if order is None:
                raise DependencyError("postgresql")
            return order

    async def get(self, order_id: UUID) -> OrderRecord | None:
        """按订单号查询，订单不存在时返回空。"""
        async with _database_call():
            return await self._fetch(f"SELECT {_COLUMNS} FROM orders WHERE order_id = $1", order_id)

    async def finish(self, order_id: UUID, payment_id: UUID | None) -> OrderRecord:
        """仅待支付订单能进入终态，后到的结果不能改写已提交的回执。"""
        async with _database_call():
            order = await self._fetch(
                f"""
                UPDATE orders SET status = $2, payment_id = $3, updated_at = now()
                WHERE order_id = $1 AND status = 'pending'
                RETURNING {_COLUMNS}
                """,
                order_id,
                "paid" if payment_id is not None else "failed",
                payment_id,
            )
            if order is None:
                order = await self.get(order_id)
            if order is None:
                raise DependencyError("postgresql")
            return order


@asynccontextmanager
async def open_orders() -> AsyncIterator[OrderStore]:
    """首次业务查询时才连接，用户、密码与库名由 asyncpg 从 PG 环境变量读取。"""
    host = os.getenv("PGHOST", "postgres")
    port = os.getenv("PGPORT", "5432")
    if not re.fullmatch(r"[A-Za-z0-9._:-]+", host):
        raise DependencyError("postgresql")
    if not re.fullmatch(r"[0-9]{1,5}", port) or not 1 <= int(port) <= 65535:
        raise DependencyError("postgresql")
    async with _database_call():
        pool = await asyncpg.create_pool(
            host=host,
            port=int(port),
            min_size=0,
            timeout=_TIMEOUT_SECONDS,
            command_timeout=_TIMEOUT_SECONDS,
        )
    try:
        yield PostgresOrderStore(pool)
    finally:
        async with _database_call():
            await pool.close()
