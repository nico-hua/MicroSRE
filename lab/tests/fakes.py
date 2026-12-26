"""只替换网络和持久化边界，在同一事件循环中测试真实服务。"""

from collections.abc import Callable
from contextlib import nullcontext
from datetime import UTC, datetime
from uuid import UUID, uuid4

import httpx

from lab.services import gateway, order, payment
from lab.services.models import CheckoutRequest, OrderRecord, PaymentResult


class MemoryOrders:
    """模拟单次提交的数据库操作，不跨 await 拆分读写。"""

    def __init__(self) -> None:
        """每个测试有独立的订单和幂等键。"""
        self.rows: dict[UUID, OrderRecord] = {}
        self.keys: dict[str, UUID] = {}

    async def create_or_get(self, body: CheckoutRequest, key: str | None) -> OrderRecord:
        """模拟唯一约束允许多个空键并复用已有订单。"""
        if key is not None and key in self.keys:
            return self.rows[self.keys[key]]
        now = datetime.now(UTC)
        row = OrderRecord(
            order_id=uuid4(),
            status="pending",
            payment_id=None,
            created_at=now,
            updated_at=now,
            **body.model_dump(),
        )
        self.rows[row.order_id] = row
        if key is not None:
            self.keys[key] = row.order_id
        return row

    async def get(self, order_id: UUID) -> OrderRecord | None:
        """读取已提交的订单快照。"""
        return self.rows.get(order_id)

    async def finish(self, order_id: UUID, payment_id: UUID | None) -> OrderRecord:
        """模拟按 pending 状态更新，已有终态不可覆盖。"""
        row = self.rows[order_id]
        if row.status == "pending":
            self.rows[order_id] = row.model_copy(
                update={
                    "status": "paid" if payment_id else "failed",
                    "payment_id": payment_id,
                    "updated_at": datetime.now(UTC),
                }
            )
        return self.rows[order_id]


class MemoryReceipts:
    """模拟 Redis 原子地保留第一份回执。"""

    def __init__(self) -> None:
        """创建空的回执存储。"""
        self.rows: dict[UUID, PaymentResult] = {}

    async def save_or_get(self, receipt: PaymentResult) -> PaymentResult:
        """同一订单只保留首份回执。"""
        return self.rows.setdefault(receipt.order_id, receipt)


APPS = ("gateway", "order", "payment")
URLS = {name: f"http://{name}.invalid:8123" for name in APPS}
PURCHASE = {"amount_cents": 2599, "currency": "CNY"}


class Lab:
    """记录真实应用间的请求与响应，只在指定的下游边界注入故障。"""

    def __init__(self) -> None:
        """所有入口和下游请求都在内存中路由，不打开网络连接。"""
        self.orders = MemoryOrders()
        self.receipts = MemoryReceipts()
        self.apps = {
            "gateway": gateway.create_app(),
            "order": order.create_app(lambda: nullcontext(self.orders)),
            "payment": payment.create_app(lambda: nullcontext(self.receipts)),
        }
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
            transport = httpx.ASGITransport(app=self.apps[name])
            response = await transport.handle_async_request(request)
        self.responses[name] = response
        return response
