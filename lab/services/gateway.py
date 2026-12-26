"""结账入口，校验用户请求并转交订单服务。"""

from fastapi import Request

from lab.services.common import create_service, post_downstream
from lab.services.models import CheckoutRequest, PaymentResult

app = create_service("gateway", downstream="order", timeout_seconds=5.0)


@app.post("/checkout")
async def checkout(body: CheckoutRequest, request: Request) -> PaymentResult:
    """提交结账请求，等待订单与支付结果。"""
    return await post_downstream(request, "/orders", body)
