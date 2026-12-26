"""结账链路共用的请求、成功响应和健康检查模型。"""

from typing import Annotated, Literal
from uuid import UUID

from pydantic import BaseModel, Field

Currency = Annotated[str, Field(pattern=r"^[A-Z]{3}$")]


class CheckoutRequest(BaseModel, extra="forbid"):
    """金额使用整数分，避免浮点运算和字符串隐式转换。"""

    amount_cents: int = Field(strict=True, gt=0)
    currency: Currency = "CNY"


class PaymentRequest(CheckoutRequest):
    """订单服务生成订单标识后发起支付。"""

    order_id: UUID


class PaymentResult(PaymentRequest):
    """三个服务返回相同的支付凭据，响应必须显式包含币种。"""

    currency: Currency = Field()
    payment_id: UUID
    status: Literal["paid"]


class Health(BaseModel):
    """仅表示当前服务自身可以响应请求。"""

    service: str
    status: Literal["ok"] = "ok"
