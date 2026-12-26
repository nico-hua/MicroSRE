"""按请求完成时间归集结账和查单指标，供单个窗口与全程汇总复用。"""

from collections import Counter
from dataclasses import dataclass, field
from math import ceil
from random import Random
from typing import Literal

Endpoint = Literal["checkout", "query"]
ErrorKind = Literal["http", "timeout", "connection", "invalid", "cancelled"]
_SAMPLE_LIMIT = 4096


@dataclass
class EndpointStats:
    """单接口的全量计数、耗时总和和有界延迟样本。"""

    count: int = 0
    errors: Counter[ErrorKind] = field(default_factory=Counter)
    statuses: Counter[int] = field(default_factory=Counter)
    _total_ms: float = 0.0
    _samples: list[float] = field(default_factory=list, repr=False)
    _rng: Random = field(default_factory=Random, repr=False)

    @property
    def failures(self) -> int:
        """每个失败请求只归入一个错误类别。"""
        return self.errors.total()

    def record(self, elapsed_ms: float, status: int | None, error: ErrorKind | None) -> None:
        """所有完结请求均计时，包括无效响应、连接失败、超时和取消。"""
        self.count += 1
        self._total_ms += elapsed_ms
        # 2xx 也可能携带无效数据，状态码与失败类型需要分别计数。
        if status is not None:
            self.statuses[status] += 1
        if error is not None:
            self.errors[error] += 1

        if self.count <= _SAMPLE_LIMIT:
            self._samples.append(elapsed_ms)
        else:
            # 蓄水池抽样让每条历史耗时等概率留在样本中，不消耗流量生成器的随机数。
            index = self._rng.randrange(self.count)
            if index < _SAMPLE_LIMIT:
                self._samples[index] = elapsed_ms

    def latency_ms(self) -> dict[str, float | None]:
        """以毫秒返回全量平均值和有界样本的最近秩分位数，空样本返回空值。"""
        if not self.count:
            return {"mean": None, "p95": None, "p99": None}
        ordered = sorted(self._samples)
        return {
            "mean": self._total_ms / self.count,
            "p95": ordered[ceil(len(ordered) * 0.95) - 1],
            "p99": ordered[ceil(len(ordered) * 0.99) - 1],
        }

    def _latency_report(self) -> str:
        """将结构化延迟统计格式化为终端摘要。"""
        latency = self.latency_ms()
        if not self.count:
            return "平均=- P95=- P99=-"
        note = "（分位数为抽样估计）" if self.count > _SAMPLE_LIMIT else ""
        return f"平均={latency['mean']:.2f} P95={latency['p95']:.2f} P99={latency['p99']:.2f}{note}"

    def format_report(self, name: str, seconds: float) -> str:
        """返回接口吞吐、延迟、响应状态码和失败分类，无法计算的值显示为短横线。"""
        succeeded = self.count - self.failures
        rate = f"{succeeded / self.count:.2%}" if self.count else "-"
        rps = f"{self.count / seconds:.2f}" if seconds > 0 else "-"
        statuses = " ".join(f"{code}={n}" for code, n in sorted(self.statuses.items())) or "-"
        return (
            f"{name}  完成={self.count} 成功={succeeded} 失败={self.failures} "
            f"成功率={rate} RPS={rps}\n"
            f"  耗时(ms) {self._latency_report()}  状态码 {statuses}\n"
            f"  失败分类 HTTP={self.errors['http']} 超时={self.errors['timeout']} "
            f"连接={self.errors['connection']} 无效响应={self.errors['invalid']} "
            f"取消={self.errors['cancelled']}"
        )


@dataclass
class TrafficStats:
    """一次统计窗口或全程汇总，因并发上限跳过的请求不计入接口指标。"""

    checkout: EndpointStats = field(default_factory=EndpointStats)
    query: EndpointStats = field(default_factory=EndpointStats)
    skipped: int = 0

    def record(
        self, endpoint: Endpoint, elapsed_ms: float, status: int | None, error: ErrorKind | None
    ) -> None:
        """按接口记录一次请求的耗时、可选状态码和失败类型。"""
        target = self.checkout if endpoint == "checkout" else self.query
        target.record(elapsed_ms, status, error)

    def format_report(self, label: str, seconds: float) -> str:
        """按调用方提供的实际时长计算两个接口的完成速率。"""
        return "\n".join(
            [
                f"{label}  时长={seconds:.2f}s  并发跳过={self.skipped}",
                self.checkout.format_report("结账 POST /checkout", seconds),
                self.query.format_report("查单 GET /orders/{order_id}", seconds),
            ]
        )
