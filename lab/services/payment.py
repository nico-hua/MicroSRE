"""模拟支付服务，不访问支付渠道或持久化交易。"""

from collections.abc import Callable
from contextlib import AbstractAsyncContextManager
from uuid import uuid4

from fastapi import APIRouter, FastAPI, Request

from lab.services.common import create_service, failure
from lab.services.models import PaymentRequest, PaymentResult, ReceiptStore
from lab.services.receipts import open_receipts
from lab.services.tracing import storage_span

router = APIRouter()


@router.post("/payments")
async def pay(body: PaymentRequest, request: Request) -> PaymentResult:
    """先由 Redis 确认首份回执，重复请求必须与原交易一致。"""
    store: ReceiptStore = request.app.state.store
    request.state.diagnostics.update(order_id=str(body.order_id), dependency="redis")
    candidate = PaymentResult(payment_id=uuid4(), status="paid", **body.model_dump())
    with storage_span(request, "redis", "SET"):
        receipt = await store.save_or_get(candidate)
    if (receipt.amount_cents, receipt.currency) != (body.amount_cents, body.currency):
        raise failure(request, 409, "payment_conflict", "payment")
    return receipt


def create_app(
    storage_factory: Callable[[], AbstractAsyncContextManager[ReceiptStore]] = open_receipts,
) -> FastAPI:
    """组装支付服务，允许离线测试注入独立存储。"""
    service = create_service("payment", storage_factory=storage_factory)
    service.include_router(router)
    return service


app = create_app()
