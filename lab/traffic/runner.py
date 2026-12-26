"""按单调时钟调度有界 HTTP 请求，统一处理窗口、收尾与中断。"""

import asyncio
import math
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass

import httpx

from lab.traffic.stats import ErrorKind, TrafficStats
from lab.traffic.workload import RequestPlan, Workload

_WINDOW_SECONDS = 10.0


def _print_report(report: str) -> None:
    """持续运行时，即使标准输出被重定向也及时交付窗口统计。"""
    print(report, flush=True)


@dataclass(frozen=True, slots=True)
class TrafficConfig:
    """单次运行的参数，所有时长单位均为秒。"""

    rps: float = 5
    duration: float = 60
    concurrency: int = 16
    timeout: float = 10
    port: int = 18080
    query_ratio: float = 0.2
    seed: int = 42

    def __post_init__(self) -> None:
        """拒绝非有限值和无效范围，避免负间隔、零并发或意外持续运行。"""
        for option, value in (("rps", self.rps), ("timeout", self.timeout)):
            if not math.isfinite(value) or value <= 0:
                raise ValueError(f"--{option} 必须是有限正数")
        if not math.isfinite(self.duration) or self.duration < 0:
            raise ValueError("--duration 必须是有限非负数，0 表示持续运行")
        if not 0 <= self.query_ratio <= 1:
            raise ValueError("--query-ratio 必须在 0 到 1 之间")
        if self.concurrency < 1:
            raise ValueError("--concurrency 必须是正整数")
        if not 1 <= self.port <= 65535:
            raise ValueError("--port 必须在 1 到 65535 之间")


async def _send(
    client: httpx.AsyncClient, plan: RequestPlan, workload: Workload, timeout: float
) -> tuple[int | None, ErrorKind | None]:
    """只发一次请求。区分服务返回的 504 和客户端自身等待超时。"""
    try:
        # HTTPX 分阶段计时，再给整次 HTTP 交换设置上限。
        async with asyncio.timeout(timeout):
            response = await plan.send(client)
    except (httpx.TimeoutException, TimeoutError):
        return None, "timeout"
    except httpx.DecodingError:
        return None, "invalid"
    except (httpx.RequestError, OSError):
        return None, "connection"

    if not response.is_success:
        return response.status_code, "http"
    if not workload.accept(plan, response):
        return response.status_code, "invalid"
    return response.status_code, None


async def run_traffic(
    config: TrafficConfig,
    *,
    transport: httpx.AsyncBaseTransport | None = None,
    clock: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    emit: Callable[[str], None] = _print_report,
) -> TrafficStats:
    """运行一次独立实验。到期等待在途请求，取消时先回收任务再关闭连接池。"""
    workload = Workload(config.seed, config.query_ratio)
    total, window = TrafficStats(), TrafficStats()
    active = 0
    drained = asyncio.Event()
    limits = httpx.Limits(
        max_connections=config.concurrency, max_keepalive_connections=config.concurrency
    )
    base_url = f"http://127.0.0.1:{config.port}"

    async def execute(plan: RequestPlan) -> None:
        """在同一事件循环中归集完结结果，取消的请求也只统计一次。"""
        nonlocal active
        sent = clock()
        status: int | None = None
        error: ErrorKind | None = "cancelled"
        try:
            status, error = await _send(client, plan, workload, config.timeout)
        finally:
            elapsed_ms = (clock() - sent) * 1000
            total.record(plan.endpoint, elapsed_ms, status, error)
            window.record(plan.endpoint, elapsed_ms, status, error)
            active -= 1
            if not active:
                drained.set()

    async with httpx.AsyncClient(
        base_url=base_url,
        timeout=config.timeout,
        limits=limits,
        transport=transport,
        trust_env=False,
        follow_redirects=False,
    ) as client:
        emit(
            f"流量运行 run_id={workload.run_id}  网关={base_url}  "
            f"目标 RPS={config.rps:g}  最大并发={config.concurrency}"
        )
        started = last_report = anchor = next_send = clock()
        deadline = started + config.duration if config.duration else math.inf
        next_report = started + _WINDOW_SECONDS
        slot = 0
        try:
            async with asyncio.TaskGroup() as tasks:
                while True:
                    now = clock()
                    if now >= next_report:
                        emit(window.format_report(f"窗口 +{now - started:.1f}s", now - last_report))
                        window = TrafficStats()
                        last_report = now
                        next_report += _WINDOW_SECONDS
                        if next_report <= now:
                            next_report = now + _WINDOW_SECONDS

                    if now >= deadline:
                        if not active:
                            break
                        # 最后一批请求可能跨过下个窗口，继续报告但不再发起请求。
                        try:
                            await asyncio.wait_for(drained.wait(), next_report - now)
                        except TimeoutError:
                            continue
                        break

                    if now >= next_send:
                        # 限制的是任务数量本身，不能先创建任务再排队等信号量。
                        if active < config.concurrency:
                            active += 1
                            drained.clear()
                            tasks.create_task(execute(workload.next_request()))
                        else:
                            total.skipped += 1
                            window.skipped += 1

                        # 从固定起点推算发送时刻，落后一整拍时重置起点，丢弃错过的机会。
                        slot += 1
                        next_send = anchor + slot / config.rps
                        if next_send <= now:
                            anchor, slot = now, 1
                            next_send = now + 1 / config.rps
                    wake = min(deadline, next_send, next_report)
                    await sleep(max(0.0, wake - clock()))
        finally:
            emit(total.format_report("整体汇总", clock() - started))
    return total
