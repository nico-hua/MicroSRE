"""演练白名单和可复现的流量、阶段参数。"""

import math
from dataclasses import dataclass

from lab.scenarios.compose import validate_project
from lab.traffic.runner import TrafficConfig


@dataclass(frozen=True)
class Scenario:
    """仅在宿主机保存目标服务和预期业务影响。"""

    target: str
    description: str
    query_fails: bool

    @property
    def expected(self) -> str:
        """三个场景均影响新结账，只有数据库故障影响查单。"""
        return "结账和查单均失败" if self.query_fails else "结账失败，已有订单仍可查询"


SCENARIOS = {
    "redis-down": Scenario("redis", "停止并恢复 Redis，会丢失临时支付回执", False),
    "postgres-down": Scenario("postgres", "停止并恢复 PostgreSQL", True),
    "payment-down": Scenario("payment", "停止并恢复 Payment", False),
}


@dataclass(frozen=True)
class Plan:
    """为一个独立项目指定一个场景，稳定阶段的时长单位为秒。"""

    project: str
    name: str
    traffic: TrafficConfig = TrafficConfig(duration=0)
    normal_seconds: float = 60
    fault_seconds: float = 60
    recovery_seconds: float = 60

    def __post_init__(self) -> None:
        """演练必须能产生两类流量，任一稳定阶段均不能跳过或无限延长。"""
        validate_project(self.project)
        if self.name not in SCENARIOS:
            raise ValueError("不支持的演练场景")
        if not 0 < self.traffic.query_ratio < 1:
            raise ValueError("混合流量的 --query-ratio 必须大于 0 且小于 1")
        for seconds in (self.normal_seconds, self.fault_seconds, self.recovery_seconds):
            if not math.isfinite(seconds) or seconds <= 0:
                raise ValueError("各阶段时长必须是有限正数")

    @property
    def scenario(self) -> Scenario:
        """只从固定白名单解析实际操作目标。"""
        return SCENARIOS[self.name]
