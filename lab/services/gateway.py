"""结账入口，校验用户请求并转交订单服务。"""

from uuid import UUID

from fastapi import APIRouter, FastAPI, Request

from lab.services.common import IdempotencyKey, create_service, post_downstream, query_order
from lab.services.models import CheckoutRequest, OrderRecord, PaymentResult

router = APIRouter()


@router.post("/checkout")
async def checkout(body: CheckoutRequest, request: Request, key: IdempotencyKey) -> PaymentResult:
    """提交结账请求，等待订单与支付结果。"""
    return await post_downstream(request, "/orders", body, key)


@router.get("/orders/{order_id}")
async def get_order(order_id: UUID, request: Request) -> OrderRecord:
    """按订单号查询 Order 已提交的状态。"""
    return await query_order(request, order_id)


def create_app() -> FastAPI:
    """为每个网关实例创建独立的客户端和指标注册表。"""
    service = create_service("gateway", downstream="order", timeout_seconds=5.0)
    service.include_router(router)
    return service


app = create_app()
