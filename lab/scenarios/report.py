"""按稳定窗口汇总流量，只保存排查所需的请求标识和数值。"""

import json
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from pathlib import Path

from lab.scenarios.definitions import Plan
from lab.traffic.runner import RequestResult
from lab.traffic.stats import EndpointStats

PHASES = {"normal": "正常", "fault": "故障", "recovery": "恢复"}


def utc_now() -> str:
    """墙钟时间只用于对照可观测性数据，不参与阶段计时。"""
    return datetime.now(UTC).isoformat()


@dataclass
class Samples:
    """复用流量统计，每个接口分别保留成功和失败的首条及最近两条例子。"""

    stats: EndpointStats = field(default_factory=EndpointStats)
    success_ids: list[str] = field(default_factory=list)
    failure_ids: list[str] = field(default_factory=list)

    def add(self, result: RequestResult) -> None:
        """每次完结只归档一次，不保存请求参数、响应或异常原文。"""
        elapsed = (result.finished - result.started) * 1000
        self.stats.record(elapsed, result.status, result.error)
        ids = self.success_ids if result.error is None else self.failure_ids
        if len(ids) == 3:
            ids.pop(1)
        ids.append(result.request_id)

    @property
    def observed(self) -> str:
        """区分成功、服务失败、其他异常及无样本，避免把错误请求当作预期故障。"""
        if not self.stats.count:
            return "无样本"
        if not self.stats.failures:
            return "成功"
        if (
            sum(n for code, n in self.stats.statuses.items() if 500 <= code < 600)
            == self.stats.count
        ):
            return "服务失败"
        return "部分失败或其他异常"

    def summary(self) -> dict[str, object]:
        """成功率使用 0 到 1 的比例，缺少样本时成功率和延迟均为空。"""
        stats = self.stats
        successes = stats.count - stats.failures
        return {
            "requests": stats.count,
            "successes": successes,
            "failures": stats.failures,
            "success_rate": successes / stats.count if stats.count else None,
            "http_statuses": dict(stats.statuses),
            "errors": dict(stats.errors),
            "latency_ms": stats.latency_ms(),
            "request_ids": {"success": self.success_ids, "failure": self.failure_ids},
            "observed": self.observed,
        }


@dataclass
class Window:
    """一个阶段的分接口统计，切换期间的请求另用一个窗口归集。"""

    checkout: Samples = field(default_factory=Samples)
    query: Samples = field(default_factory=Samples)
    skipped: int = 0
    started_at: str | None = None
    ended_at: str | None = None
    seconds: float | None = None

    @property
    def healthy(self) -> bool:
        """两个接口均要有成功样本，且不能已有失败。"""
        return self.checkout.observed == self.query.observed == "成功"

    def summary(self) -> dict[str, object]:
        """序列化分接口数据和实际窗口边界。"""
        result = {
            "checkout": self.checkout.summary(),
            "query": self.query.summary(),
            "skipped": self.skipped,
        }
        if self.started_at is not None:
            result.update(started_at=self.started_at, ended_at=self.ended_at, seconds=self.seconds)
        return result


@dataclass
class Operation:
    """记录实际命令及状态确认所占的时间，失败时同样保留边界。"""

    started_at: str | None = None
    ended_at: str | None = None
    succeeded: bool | None = None

    @contextmanager
    def measure(self) -> Iterator[None]:
        """只有命令与状态确认都正常返回才算成功。"""
        self.started_at = utc_now()
        self.succeeded = False
        try:
            yield
            self.succeeded = True
        finally:
            self.ended_at = utc_now()


class Report:
    """跟踪一次演练的状态，事件循环内同步切换统计窗口。"""

    def __init__(self, plan: Plan, run_id: str, clock: Callable[[], float]) -> None:
        """初始化时未进行任何 Compose 操作。"""
        self.plan = plan
        self.clock = clock
        self.run_id = run_id
        self.started_at = utc_now()
        self.port: int | None = None
        self.phases = {name: Window() for name in PHASES}
        self.transition = Window()
        self._current = self.transition
        self._since = 0.0
        self.injection = Operation()
        self.restoration = Operation()
        self.status = "failed"
        self.message = ""
        self.manual_command: str | None = None

    @contextmanager
    def phase(self, name: str) -> Iterator[None]:
        """只把完整落在稳定阶段内的请求计入该阶段。"""
        window = self.phases[name]
        self._current = window
        self._since = self.clock()
        window.started_at = utc_now()
        try:
            yield
        finally:
            window.seconds = self.clock() - self._since
            window.ended_at = utc_now()
            self._current = self.transition

    def record(self, result: RequestResult) -> None:
        """回调与 HTTP 完结同步，早于当前阶段发出的请求属于切换期。"""
        window = self._current if result.started >= self._since else self.transition
        target = window.checkout if result.endpoint == "checkout" else window.query
        target.add(result)

    def skip(self) -> None:
        """并发已满时尚未生成请求，单独计数。"""
        self._current.skipped += 1

    def evaluate(self) -> None:
        """按接口判断预期业务影响与恢复，不使用特定 5xx 码或 Span 数量。"""
        fault = self.phases["fault"]
        expected_query = "服务失败" if self.plan.scenario.query_fails else "成功"
        if not self.phases["recovery"].healthy:
            self.message = "已恢复容器，业务恢复阶段存在失败或缺少样本"
        elif fault.checkout.observed != "服务失败" or fault.query.observed != expected_query:
            self.message = "故障阶段的业务表现与预期不符或缺少样本"
        else:
            self.status = "completed"
            self.message = "故障表现符合预期，结账和查单均已恢复"

    def save(self, path: Path) -> None:
        """仅从白名单字段生成独立报告，避免把运行环境或异常正文写入磁盘。"""
        plan = self.plan
        traffic = plan.traffic
        data = {
            "run_id": self.run_id,
            "project": plan.project,
            "scenario": plan.name,
            "target": plan.scenario.target,
            "expected": plan.scenario.expected,
            "started_at": self.started_at,
            "ended_at": utc_now(),
            "traffic": {
                "port": self.port,
                "rps": traffic.rps,
                "concurrency": traffic.concurrency,
                "timeout": traffic.timeout,
                "query_ratio": traffic.query_ratio,
                "seed": traffic.seed,
            },
            "phases": {name: window.summary() for name, window in self.phases.items()},
            "transition": self.transition.summary(),
            "injection": asdict(self.injection),
            "restoration": asdict(self.restoration),
            "manual_command": self.manual_command,
            "status": self.status,
            "message": self.message,
        }
        with path.open("x", encoding="utf-8") as file:
            json.dump(data, file, ensure_ascii=False, allow_nan=False, indent=2)
            file.write("\n")
