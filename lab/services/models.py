"""结账链路共用的请求、成功响应和健康检查模型。"""

from datetime import datetime
from typing import Annotated, Literal, Protocol, Self
from uuid import UUID

from pydantic import BaseModel, Field, model_validator

Currency = Annotated[str, Field(pattern=r"^[A-Z]{3}$")]


class CheckoutRequest(BaseModel, extra="forbid"):
    """金额使用整数分，避免浮点运算和字符串隐式转换。"""

    amount_cents: int = Field(strict=True, gt=0, le=2**63 - 1)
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


class OrderRecord(PaymentRequest):
    """可查询的订单快照，幂等键仅用于数据库内部查重。"""

    currency: Currency = Field()
    status: Literal["pending", "paid", "failed"]
    payment_id: UUID | None
    created_at: datetime
    updated_at: datetime

    @model_validator(mode="after")
    def check_payment(self) -> Self:
        """仅已支付订单允许且必须携带支付号。"""
        if (self.status == "paid") != (self.payment_id is not None):
            raise ValueError("订单状态和支付号不一致")
        return self


class DependencyError(Exception):
    """仅携带依赖名称和超时分类，隔离驱动的原始异常。"""

    def __init__(
        self, dependency: Literal["postgresql", "redis"], *, timeout: bool = False
    ) -> None:
        """保留可安全用于日志和 HTTP 响应的错误信息。"""
        super().__init__(dependency)
        self.dependency = dependency
        self.timeout = timeout

    @property
    def code(self) -> str:
        """让响应、日志、指标和存储 Span 共用安全的直接依赖错误分类。"""
        return "dependency_timeout" if self.timeout else "dependency_unavailable"


class OrderStore(Protocol):
    """每次写入独立提交，不向 HTTP 调用方暴露事务或连接。"""

    async def create_or_get(self, body: CheckoutRequest, key: str | None) -> OrderRecord:
        """按可选的幂等键创建或取回订单。"""
        ...

    async def get(self, order_id: UUID) -> OrderRecord | None:
        """按订单号查询当前状态。"""
        ...

    async def finish(self, order_id: UUID, payment_id: UUID | None) -> OrderRecord:
        """仅从 pending 进入终态，支付号为空代表明确失败。"""
        ...


class ReceiptStore(Protocol):
    """按订单号保存限时有效的支付回执。"""

    async def save_or_get(self, receipt: PaymentResult) -> PaymentResult:
        """原子保存首份回执，已有回执时返回原值。"""
        ...
