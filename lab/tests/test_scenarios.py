"""用同一个虚拟时间轴验证演练流程、结果归属、恢复和资源回收。"""

import asyncio
import json
from collections.abc import Callable
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest

from lab.scenarios import runner
from lab.scenarios.compose import ComposeError
from lab.scenarios.definitions import Plan
from lab.scenarios.report import Report
from lab.traffic.runner import RequestResult, TrafficConfig
from lab.traffic.stats import Endpoint, ErrorKind
from lab.traffic.workload import Workload

pytestmark = pytest.mark.asyncio


class Experiment:
    """模拟一个已运行的项目、一次流量任务和可控的阶段边界。"""

    def __init__(self, directory: Path) -> None:
        """注入的时间从非零起点开始，秒数与墙钟无关。"""
        self.directory = directory
        self.now = 100.0
        self.target = ""
        self.needs_restore = False
        self.manual_command = "docker compose -p isolated start redis"
        self.events: list[str] = []
        self.run_id = ""
        self.on_result: Callable[[RequestResult], None]
        self.on_skip: Callable[[], None]
        self.sequence = 0
        self.mode = ""
        self.break_traffic = asyncio.Event()

    def compose(self, project: str, target: str) -> "Experiment":
        """记录组装时真正注入的目标。"""
        assert project == "isolated"
        self.target = target
        return self

    async def preflight(self) -> int:
        """预检失败时不得创建流量或尝试恢复。"""
        self.events.append("check")
        if self.mode == "unhealthy":
            raise ComposeError("目标不健康")
        return 18123

    async def gateway(self, port: int) -> None:
        """检查连接的是从项目映射发现的端口。"""
        assert port == 18123

    async def traffic(
        self,
        config: TrafficConfig,
        *,
        workload: Workload,
        on_result: Callable[[RequestResult], None],
        on_skip: Callable[[], None],
        stop: asyncio.Event,
        **kwargs: object,
    ) -> None:
        """阶段间始终复用同一运行标识，退出时留下连接回收记录。"""
        assert config.duration == 0 and config.port == 18123 and not self.run_id
        self.run_id = workload.run_id
        self.on_result, self.on_skip = on_result, on_skip
        self.events.append("traffic")
        try:
            if self.mode == "early":
                return
            if self.mode == "traffic-error":
                await self.break_traffic.wait()
                raise RuntimeError("private-marker")
            await stop.wait()
            self.sample("query", 200)
        finally:
            self.events.append("closed")

    def sample(
        self,
        endpoint: Endpoint,
        status: int | None,
        error: ErrorKind | None = None,
        elapsed: float = 0.25,
    ) -> None:
        """只传递与流量生成器一致的结构化记录。"""
        self.sequence += 1
        request_id = f"traffic-{self.run_id}-{self.sequence}"
        self.on_result(
            RequestResult(endpoint, request_id, self.now - elapsed, self.now, status, error)
        )

    async def stop(self) -> None:
        """模拟停止命令已发出后超时，以及停机中途完结的请求。"""
        self.needs_restore = True
        self.events.append("stop")
        self.now += 2
        self.sample("checkout", 502, "http")
        if self.mode == "stop-timeout":
            raise ComposeError("停机超时")

    async def restore(self) -> None:
        """恢复流程由调度器等待，不能在容器健康前进入下一阶段。"""
        self.events.append("restore")
        if self.mode == "restore-failed":
            raise ComposeError("无法恢复")
        self.now += 3
        self.on_skip()
        self.needs_restore = False

    async def sleep(self, seconds: float) -> None:
        """模拟稳定流量、切换时在途的请求以及不同阶段的异常。"""
        await asyncio.sleep(0)
        self.events.append(str(seconds))
        self.now += seconds
        if seconds == 10:
            self.sample("checkout", 200)
            if self.mode != "no-query":
                self.sample("query", 200)
            if self.mode == "dirty":
                self.sample("checkout", None, "connection")
        elif seconds == 20:
            if self.mode == "cancel":
                raise asyncio.CancelledError
            if self.mode == "traffic-error":
                self.break_traffic.set()
                await asyncio.Event().wait()
            if self.mode == "exception":
                raise RuntimeError("private-marker")
            # 在停机前发起，直到故障窗口才返回，不能拿它判断故障结果。
            self.sample("checkout", 200, elapsed=23)
            if self.mode != "no-fault":
                self.sample("checkout", 503, "http")
                self.sample("checkout", 504, "http")
                if self.mode == "unrelated":
                    self.sample("checkout", 422, "http")
                if self.target == "postgres":
                    self.sample("query", 502, "http")
                else:
                    self.sample("query", 200)
            self.on_skip()
        else:
            self.sample("checkout", 504, "http", elapsed=31)
            for _ in range(12):
                self.sample("checkout", 200)
            if self.mode != "no-recovery":
                self.sample("query", 200)

    async def run(self, name: str = "redis-down") -> dict[str, Any]:
        """从磁盘读取最终交付物，检查无原始异常泄漏、无遗留锁。"""
        plan = Plan("isolated", name, TrafficConfig(seed=8), 10, 20, 30)
        report = await runner.run_scenario(
            plan, directory=self.directory, clock=lambda: self.now, sleep=self.sleep
        )
        path = self.directory / f"{report.run_id}.json"
        text = path.read_text(encoding="utf-8")
        assert "private-marker" not in text and "idempotency" not in text.lower()
        assert not list(self.directory.glob("*.lock"))
        return json.loads(text)


@pytest.fixture
def experiment(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Experiment:
    """替换外部边界，不执行 Docker、真实网络请求或计时等待。"""
    lab = Experiment(tmp_path)
    monkeypatch.setattr(runner, "Compose", lab.compose)
    monkeypatch.setattr(runner, "_check_gateway", lab.gateway)
    monkeypatch.setattr(runner, "run_traffic", lab.traffic)
    return lab


@pytest.mark.parametrize("target", ["redis", "postgres", "payment"])
async def test_full_scenario(experiment: Experiment, target: str) -> None:
    """验证三阶段、接口差异、调用次序、分位数与代表性请求上限。"""
    data = await experiment.run(f"{target}-down")
    assert data["status"] == "completed" and data["target"] == experiment.target == target
    assert data["run_id"] == experiment.run_id
    assert data["traffic"]["port"] == 18123 and data["traffic"]["seed"] == 8
    assert experiment.events == ["check", "traffic", "10", "stop", "20", "restore", "30", "closed"]
    assert data["injection"]["succeeded"] and data["restoration"]["succeeded"]
    phases = data["phases"]
    assert [p["seconds"] for p in phases.values()] == [10, 20, 30]
    for part in [data, *phases.values(), data["injection"], data["restoration"]]:
        start = datetime.fromisoformat(part["started_at"])
        assert start.utcoffset() == timedelta(0) and start <= datetime.fromisoformat(
            part["ended_at"]
        )
    fault = phases["fault"]
    assert fault["skipped"] == 1
    assert fault["query"]["success_rate"] == (0 if target == "postgres" else 1)
    orders = fault["checkout"]
    assert orders["http_statuses"] == {"503": 1, "504": 1}
    assert orders["requests"] == orders["failures"] == 2 and orders["errors"] == {"http": 2}
    assert orders["latency_ms"] == {"mean": 250, "p95": 250, "p99": 250}
    assert len(orders["request_ids"]["failure"]) == 2
    samples = phases["recovery"]["checkout"]["request_ids"]["success"]
    assert len(samples) == 3 and all(experiment.run_id in value for value in samples)
    transition = data["transition"]
    assert transition["skipped"] == 1 and transition["checkout"]["requests"] == 3
    assert transition["query"]["requests"] == 1


@pytest.mark.parametrize("mode", ["unhealthy", "early", "no-query", "dirty"])
async def test_unsafe_baseline_does_not_stop(experiment: Experiment, mode: str) -> None:
    """缺少样本、预检失败、流量终止或已有失败时均禁止注入。"""
    experiment.mode = mode
    data = await experiment.run()
    assert data["status"] == "failed"
    assert "stop" not in experiment.events and "restore" not in experiment.events
    assert data["injection"]["succeeded"] is None
    assert ("traffic" in experiment.events) == ("closed" in experiment.events)
    if mode == "no-query":
        query = data["phases"]["normal"]["query"]
        assert query["success_rate"] is None and query["latency_ms"]["p95"] is None
        assert query["observed"] == "无样本"


@pytest.mark.parametrize(
    "mode",
    [
        "cancel",
        "stop-timeout",
        "exception",
        "traffic-error",
        "no-fault",
        "no-recovery",
        "unrelated",
    ],
)
async def test_restore_even_on_errors(experiment: Experiment, mode: str) -> None:
    """超时、中断、流量异常和业务不符都要回收任务并如实报告。"""
    experiment.mode = mode
    data = await experiment.run()
    assert data["status"] == ("interrupted" if mode == "cancel" else "failed")
    assert data["restoration"]["succeeded"] and not experiment.needs_restore
    assert experiment.events.count("restore") == experiment.events.count("closed") == 1
    if mode == "stop-timeout":
        assert data["injection"]["succeeded"] is False and "20" not in experiment.events


async def test_failed_recovery_keeps_manual_command(experiment: Experiment) -> None:
    """不把失败恢复写成业务成功，也不继续恢复阶段流量。"""
    experiment.mode = "restore-failed"
    data = await experiment.run()
    assert data["status"] == "restore_failed" and not data["restoration"]["succeeded"]
    assert data["manual_command"] == experiment.manual_command
    assert "30" not in experiment.events and experiment.events[-1] == "closed"


async def test_cancel_during_recovery(
    experiment: Experiment, monkeypatch: pytest.MonkeyPatch
) -> None:
    """第一次中断恰好发生在恢复期间时，必须等待恢复任务返回再退出。"""
    entered = asyncio.Event()
    release = asyncio.Event()
    restore = experiment.restore

    async def wait_for_health() -> None:
        """模拟仍在等待健康检查的服务。"""
        entered.set()
        await release.wait()
        await restore()

    monkeypatch.setattr(experiment, "restore", wait_for_health)
    task = asyncio.create_task(experiment.run())
    await asyncio.wait_for(entered.wait(), timeout=2)
    task.cancel()
    await asyncio.sleep(0)
    assert experiment.needs_restore and not task.done()
    release.set()
    data = await task
    assert data["status"] == "interrupted" and data["restoration"]["succeeded"]
    assert experiment.events[-2:] == ["restore", "closed"]


async def test_manual_recovery_survives_report_error(
    experiment: Experiment, monkeypatch: pytest.MonkeyPatch
) -> None:
    """磁盘和容器同时异常时仍可提示恢复命令，不丢失该操作信息。"""
    experiment.mode = "restore-failed"

    def fail_save(report: Report, path: Path) -> None:
        """模拟写入受阻。"""
        raise OSError("private-marker")

    monkeypatch.setattr(Report, "save", fail_save)
    with pytest.raises(runner.ReportWriteError) as exc:
        await experiment.run()
    assert exc.value.manual_command == experiment.manual_command
    assert "private-marker" not in str(exc.value)


async def test_parallel_invocation_keeps_first_lock(experiment: Experiment) -> None:
    """竞争失败的第二个调用不会接管第一个调用的资源。"""
    with runner._exclusive(experiment.directory, "isolated"):
        result = await runner.run_scenario(
            Plan("isolated", "redis-down"), directory=experiment.directory
        )
        assert isinstance(result, Report) and result.status == "failed"
        assert (experiment.directory / ".isolated.lock").exists() and not experiment.events


@pytest.mark.parametrize("mode", ["ok", "wrong", "timeout", "redirect"])
async def test_gateway_preflight(mode: str, monkeypatch: pytest.MonkeyPatch) -> None:
    """仅允许本机端口直接返回正确的存活响应，拒绝跳转和无关应用。"""

    def handler(request: httpx.Request) -> httpx.Response:
        """验证预检使用的是 Docker 返回的精确地址。"""
        assert str(request.url) == "http://127.0.0.1:18099/health"
        if mode == "timeout":
            raise httpx.TimeoutException("private-marker")
        if mode == "redirect":
            return httpx.Response(302, headers={"Location": "http://elsewhere.invalid/"})
        return httpx.Response(
            200, json={"service": "order" if mode == "wrong" else "gateway", "status": "ok"}
        )

    original = httpx.AsyncClient
    monkeypatch.setattr(
        httpx, "AsyncClient", lambda **kw: original(transport=httpx.MockTransport(handler), **kw)
    )
    if mode == "ok":
        await runner._check_gateway(18099)
    else:
        with pytest.raises(ComposeError) as exc:
            await runner._check_gateway(18099)
        assert "private-marker" not in str(exc.value)
