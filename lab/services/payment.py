"""模拟支付服务，不访问支付渠道或持久化交易。"""

from uuid import uuid4

from lab.services.common import create_service
from lab.services.models import PaymentRequest, PaymentResult

app = create_service("payment")


@app.post("/payments")
async def pay(body: PaymentRequest) -> PaymentResult:
    """接受有效的订单，生成支付标识并回传订单金额和币种。"""
    return PaymentResult(payment_id=uuid4(), status="paid", **body.model_dump())
