"""单次调查的资源上限与独立的执行状态。"""

from collections.abc import Callable

from pydantic import BaseModel, Field

from microsre.agent.messages import StopReason
from microsre.agent.stats import ExecutionStats


class ExecutionLimits(BaseModel, frozen=True, extra="forbid", strict=True, allow_inf_nan=False):
    """限制模型轮数、工具请求和累计用量，时限单位为秒，重试上限按轮计算。"""

    max_steps: int = Field(default=10, ge=1)
    max_tool_calls: int = Field(default=30, ge=1)
    max_total_tokens: int | None = Field(default=None, ge=1)
    timeout_seconds: float = Field(default=120.0, gt=0)
    tool_timeout_seconds: float = Field(default=30.0, gt=0)
    max_retries: int = Field(default=2, ge=0)


class ExecutionBudget:
    """只属于一次 run 的计时、统计与连续工具调用状态。"""

    def __init__(self, limits: ExecutionLimits, clock: Callable[[], float]) -> None:
        """从调查开始时的单调时刻计算截止时间。"""
        self.limits = limits
        self.stats = ExecutionStats()
        self.clock = clock
        self.started_at = clock()
        self.deadline = self.started_at + limits.timeout_seconds
        self._last_call: tuple[str, str] | None = None
        self._consecutive = 0

    def remaining_seconds(self) -> float:
        """返回本次调查的剩余秒数。"""
        return max(0.0, self.deadline - self.clock())

    def exhausted(self) -> StopReason | None:
        """模型与工具共享的停止条件，轮数只在开启新一轮前检查。"""
        if self.remaining_seconds() <= 0:
            return "timeout"
        total = self.stats.usage.total_tokens
        limit = self.limits.max_total_tokens
        if limit is not None and total is not None and total >= limit:
            return "max_tokens"
        if self.stats.tool_call_count >= self.limits.max_tool_calls:
            return "max_tool_calls"
        return None

    def allow_execution(self, name: str, normalized_arguments: str) -> bool:
        """只按实际启动的工具连续计数，拒绝重复请求不会重置计数。"""
        signature = (name, normalized_arguments)
        if signature != self._last_call:
            self._last_call = signature
            self._consecutive = 0
        if self._consecutive >= 3:
            return False
        self._consecutive += 1
        self.stats.tool_execution_count += 1
        return True
