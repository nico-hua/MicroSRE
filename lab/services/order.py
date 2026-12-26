"""订单服务，生成订单标识并请求支付。"""

from uuid import uuid4

from fastapi import Request

from lab.services.common import create_service, post_downstream
from lab.services.models import CheckoutRequest, PaymentRequest, PaymentResult

app = create_service("order", downstream="payment", timeout_seconds=3.0)


@app.post("/orders", status_code=201)
async def create_order(body: CheckoutRequest, request: Request) -> PaymentResult:
    """为当前订单生成独立标识，仅在支付成功后返回创建成功。"""
    payment = PaymentRequest(order_id=uuid4(), **body.model_dump())
    return await post_downstream(request, "/payments", payment)
