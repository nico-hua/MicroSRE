"""结账入口，校验用户请求并转交订单服务。"""

from uuid import UUID

from fastapi import Request

from lab.services.common import IdempotencyKey, create_service, post_downstream, query_order
from lab.services.models import CheckoutRequest, OrderRecord, PaymentResult

app = create_service("gateway", downstream="order", timeout_seconds=5.0)


@app.post("/checkout")
async def checkout(body: CheckoutRequest, request: Request, key: IdempotencyKey) -> PaymentResult:
    """提交结账请求，等待订单与支付结果。"""
    return await post_downstream(request, "/orders", body, key)


@app.get("/orders/{order_id}")
async def get_order(order_id: UUID, request: Request) -> OrderRecord:
    """按订单号查询 Order 已提交的状态。"""
    return await query_order(request, order_id)
