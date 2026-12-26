"""生成结账与查单请求，只从通过校验的结账回执中选择查询目标。"""

from collections import deque
from dataclasses import dataclass
from random import Random
from uuid import UUID, uuid4

import httpx

from lab.traffic.stats import Endpoint


@dataclass(frozen=True, slots=True)
class _Receipt:
    """保存核对订单所需的最小支付信息。"""

    order_id: UUID
    payment_id: UUID
    amount_cents: int


@dataclass(frozen=True, slots=True)
class RequestPlan:
    """固定本次请求的标识、金额及可选的查单目标。"""

    request_id: str
    amount_cents: int
    receipt: _Receipt | None = None

    @property
    def endpoint(self) -> Endpoint:
        """按是否已有目标回执区分结账和查单。"""
        return "query" if self.receipt else "checkout"

    async def send(self, client: httpx.AsyncClient) -> httpx.Response:
        """只向网关发一次请求，传输异常交由调度方统计。"""
        headers = {"X-Request-ID": self.request_id}
        if self.receipt:
            return await client.get(
                f"/orders/{self.receipt.order_id}", headers=headers, follow_redirects=False
            )
        headers["Idempotency-Key"] = str(uuid4())
        return await client.post(
            "/checkout",
            headers=headers,
            json={"amount_cents": self.amount_cents, "currency": "CNY"},
            follow_redirects=False,
        )


def _uuid(value: object) -> UUID | None:
    """仅接受能解析成 UUID 的字符串，不向调用方暴露错误原文。"""
    if not isinstance(value, str):
        return None
    try:
        return UUID(value)
    except ValueError:
        return None


class Workload:
    """在一次运行中生成可复现的业务选择，维护最近成功的订单。"""

    def __init__(self, seed: int, query_ratio: float) -> None:
        """种子仅影响业务选择和参数，请求标识与幂等键独立生成。"""
        self.run_id = uuid4().hex
        self._rng = Random(seed)
        self._query_ratio = query_ratio
        self._sequence = 0
        self._receipts: deque[_Receipt] = deque(maxlen=1024)

    def next_request(self) -> RequestPlan:
        """分配递增标识，尚无可查询的订单时回退到结账。"""
        self._sequence += 1
        request_id = f"traffic-{self.run_id}-{self._sequence}"
        # 每次都按相同顺序抽样，避免回执到达早晚和池大小改变后续随机序列。
        query = self._rng.random() < self._query_ratio
        amount = self._rng.randint(1, 100_000)
        position = self._rng.random()
        if query and self._receipts:
            receipt = self._receipts[int(position * len(self._receipts))]
            return RequestPlan(request_id, receipt.amount_cents, receipt)
        return RequestPlan(request_id, amount)

    def accept(self, plan: RequestPlan, response: httpx.Response) -> bool:
        """核对响应与请求，查单还要核对原支付号，只有成功结账才入池。"""
        if response.status_code != 200:
            return False
        try:
            data = response.json()
        except (ValueError, RecursionError):
            return False
        if not isinstance(data, dict):
            return False

        order_id = _uuid(data.get("order_id"))
        payment_id = _uuid(data.get("payment_id"))
        amount = data.get("amount_cents")
        if (
            order_id is None
            or payment_id is None
            or type(amount) is not int
            or amount != plan.amount_cents
            or data.get("currency") != "CNY"
            or data.get("status") != "paid"
            or response.headers.get("X-Request-ID", plan.request_id) != plan.request_id
            or (
                "X-Order-ID" in response.headers
                and _uuid(response.headers["X-Order-ID"]) != order_id
            )
        ):
            return False

        receipt = _Receipt(order_id, payment_id, amount)
        if plan.receipt:
            return receipt == plan.receipt
        self._receipts.append(receipt)
        return True
