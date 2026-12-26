"""订单服务，协调独立提交的订单状态和下游模拟支付。"""

from collections.abc import Callable
from contextlib import AbstractAsyncContextManager
from uuid import UUID

from fastapi import APIRouter, FastAPI, HTTPException, Request

from lab.services.common import IdempotencyKey, create_service, failure, post_downstream
from lab.services.models import (
    CheckoutRequest,
    OrderRecord,
    OrderStore,
    PaymentRequest,
    PaymentResult,
)
from lab.services.postgres import open_orders
from lab.services.tracing import storage_span

router = APIRouter()


@router.post("/orders", status_code=201)
async def create_order(
    body: CheckoutRequest, request: Request, key: IdempotencyKey
) -> PaymentResult:
    """先提交订单，再请求支付。相同幂等键只能用于同一笔交易。"""
    store: OrderStore = request.app.state.store
    request.state.diagnostics["dependency"] = "postgresql"
    with storage_span(request, "postgresql", "create_or_get"):
        order = await store.create_or_get(body, key)
    if (order.amount_cents, order.currency) != (body.amount_cents, body.currency):
        raise failure(request, 409, "idempotency_conflict", "order")

    request.state.diagnostics["order_id"] = str(order.order_id)
    if order.status == "pending":
        payment = PaymentRequest(order_id=order.order_id, **body.model_dump())
        try:
            receipt = await post_downstream(request, "/payments", payment)
        except HTTPException as exc:
            # 仅明确的支付冲突可判为失败。超时、通信错误、无效回执均保留 pending。
            if exc.status_code != 409:
                raise
            payment_id = None
        else:
            payment_id = receipt.payment_id
        with storage_span(request, "postgresql", "finish"):
            order = await store.finish(order.order_id, payment_id)

    # 并发请求可能已先提交终态，只按数据库最终保存的支付号响应。
    if order.payment_id is None:
        raise failure(request, 409, "payment_failed", "order")
    return PaymentResult(
        order_id=order.order_id,
        payment_id=order.payment_id,
        amount_cents=order.amount_cents,
        currency=order.currency,
        status="paid",
    )


@router.get("/orders/{order_id}")
async def get_order(order_id: UUID, request: Request) -> OrderRecord:
    """只查询数据库，读取 pending 订单时不会触发支付。"""
    store: OrderStore = request.app.state.store
    request.state.diagnostics.update(dependency="postgresql", order_id=str(order_id))
    with storage_span(request, "postgresql", "get"):
        order = await store.get(order_id)
    if order is None:
        raise failure(request, 404, "order_not_found", "order")
    return order


def create_app(
    storage_factory: Callable[[], AbstractAsyncContextManager[OrderStore]] = open_orders,
) -> FastAPI:
    """组装订单服务，允许离线测试注入独立存储。"""
    service = create_service("order", downstream="payment", storage_factory=storage_factory)
    service.include_router(router)
    return service


app = create_app()
