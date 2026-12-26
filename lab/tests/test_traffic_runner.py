"""用单调虚拟时钟和内存 HTTP 传输验证调度、故障恢复及资源释放。"""

import asyncio
import json
from uuid import uuid4

import httpx
import pytest

from lab.traffic.runner import RequestResult, TrafficConfig, run_traffic
from lab.traffic.workload import Workload

pytestmark = pytest.mark.asyncio


class Clock:
    """推进发送时间之前，先让刚创建的请求执行到首个阻塞点。"""

    def __init__(self) -> None:
        """使用非零起点，避免把单调时间当作已运行时长。"""
        self.now = 1234.0

    def __call__(self) -> float:
        """返回当前测试时间。"""
        return self.now

    async def sleep(self, delay: float) -> None:
        """仅向事件循环让出控制权，无真实等待。"""
        assert delay >= 0
        await asyncio.sleep(0)
        self.now += delay


def paid(request: httpx.Request) -> httpx.Response:
    """返回与请求金额和币种一致的支付凭据。"""
    body = json.loads(request.content)
    return httpx.Response(
        200, json={**body, "order_id": str(uuid4()), "payment_id": str(uuid4()), "status": "paid"}
    )


async def test_fixed_rate_and_windows() -> None:
    """发送时刻由速率决定，窗口在 10 秒处滚动，总量不受清零影响。"""
    clock = Clock()
    reports: list[str] = []
    times: list[float] = []

    def respond(request: httpx.Request) -> httpx.Response:
        """记录实际请求时间及端口。"""
        assert str(request.url) == "http://127.0.0.1:18081/checkout"
        assert all(value == 0.75 for value in request.extensions["timeout"].values())
        times.append(clock())
        return paid(request)

    stats = await run_traffic(
        TrafficConfig(rps=2.5, duration=21, port=18081, timeout=0.75, query_ratio=0),
        clock=clock,
        sleep=clock.sleep,
        emit=reports.append,
        transport=httpx.MockTransport(respond),
    )
    assert times == pytest.approx([1234 + i / 2.5 for i in range(53)])
    assert stats.checkout.count == 53 and stats.skipped == 0
    assert len(reports) == 4
    assert "完成=25" in reports[1] and "完成=25" in reports[2]
    assert "完成=53" in reports[-1] and "汇总" in reports[-1]


async def test_idle_window_at_very_low_rate() -> None:
    """相邻请求跨多个窗口时仍按时发布空窗口。"""
    clock = Clock()
    reports: list[str] = []
    stats = await run_traffic(
        TrafficConfig(rps=0.01, duration=20),
        clock=clock,
        sleep=clock.sleep,
        emit=reports.append,
        transport=httpx.MockTransport(paid),
    )
    assert stats.checkout.count == 1
    assert len(reports) == 4
    assert "完成=1" in reports[1] and "完成=0" in reports[2]


async def test_no_burst_after_loop_delay() -> None:
    """唤醒过晚时丢弃已错过的发送时刻，不能瞬间追赶。"""
    clock = Clock()
    times: list[float] = []

    async def stall(delay: float) -> None:
        """首次等待期间模拟事件循环被其他工作占用。"""
        await clock.sleep(delay + (2.0 if len(times) == 0 else 0.0))

    def respond(request: httpx.Request) -> httpx.Response:
        """记录每次到达传输层的时间。"""
        times.append(clock())
        return paid(request)

    await run_traffic(
        TrafficConfig(rps=4, duration=3, query_ratio=0),
        clock=clock,
        sleep=stall,
        emit=lambda _: None,
        transport=httpx.MockTransport(respond),
    )
    assert times == pytest.approx([1234, 1236.25, 1236.5, 1236.75])


async def test_full_capacity_skips_instead_of_queuing() -> None:
    """两个长期在途请求耗尽并发名额，释放后只处理未来时刻的请求。"""
    clock, release = Clock(), asyncio.Event()
    starts: list[float] = []
    skipped: list[float] = []
    results: list[RequestResult] = []

    async def block(request: httpx.Request) -> httpx.Response:
        """阻塞到指定的虚拟时刻，判断是否发生排队补发。"""
        starts.append(clock())
        await release.wait()
        return paid(request)

    async def advance(delay: float) -> None:
        """在第三次和第四次到期被跳过后放行前两个请求。"""
        await clock.sleep(delay)
        if clock() >= 1235:
            release.set()
            await asyncio.sleep(0)

    stats = await run_traffic(
        TrafficConfig(rps=4, duration=1.5, concurrency=2, query_ratio=0),
        clock=clock,
        sleep=advance,
        on_result=results.append,
        on_skip=lambda: skipped.append(clock()),
        emit=lambda _: None,
        transport=httpx.MockTransport(block),
    )
    assert starts == [1234, 1234.25, 1235, 1235.25]
    assert stats.skipped == 2 and stats.checkout.count == 4
    assert skipped == [1234.5, 1234.75]
    assert sorted(row.started for row in results) == starts
    assert all(row.finished >= 1235 for row in results)


async def test_failures_are_counted_once_and_traffic_continues() -> None:
    """覆盖客户端超时、连接错误、HTTP 错误和无效响应，末次请求正常恢复。"""
    clock = Clock()
    reports: list[str] = []
    ids: list[str] = []
    keys: list[str] = []
    results: list[RequestResult] = []

    def respond(request: httpx.Request) -> httpx.Response:
        """每次返回不同结果，异常原文和响应正文均不应输出。"""
        ids.append(request.headers["X-Request-ID"])
        keys.append(request.headers["Idempotency-Key"])
        if len(ids) == 1:
            raise httpx.ReadTimeout("private-marker")
        if len(ids) == 2:
            raise httpx.ConnectError("private-marker")
        if len(ids) == 3:
            return httpx.Response(504, text="private-marker")
        if len(ids) == 4:
            return httpx.Response(200, text="private-marker")
        return paid(request)

    stats = await run_traffic(
        TrafficConfig(duration=1, query_ratio=1),
        on_result=results.append,
        clock=clock,
        sleep=clock.sleep,
        emit=reports.append,
        transport=httpx.MockTransport(respond),
    )
    assert len(ids) == len(set(ids)) == len(set(keys)) == 5
    assert stats.checkout.count == 5 and stats.checkout.failures == 4
    assert stats.checkout.errors == {"timeout": 1, "connection": 1, "http": 1, "invalid": 1}
    assert stats.checkout.statuses == {504: 1, 200: 2} and stats.query.count == 0
    assert len(reports) == 2 and "private-marker" not in str(reports)
    assert all(key not in str(reports) for key in keys)
    assert [row.request_id for row in results] == ids
    assert [(row.status, row.error) for row in results] == [
        (None, "timeout"),
        (None, "connection"),
        (504, "http"),
        (200, "invalid"),
        (200, None),
    ]
    assert "private-marker" not in str(results) and all(key not in str(results) for key in keys)


@pytest.mark.parametrize("with_stop", [False, True])
async def test_cancellation_closes_inflight_and_transport(with_stop: bool) -> None:
    """持续模式被取消时，先结束请求，再关闭复用的客户端，仍输出汇总。"""
    started, stopped, closed = asyncio.Event(), asyncio.Event(), asyncio.Event()
    reports: list[str] = []
    results: list[RequestResult] = []

    async def wait_for_cancel(request: httpx.Request) -> httpx.Response:
        """保留在途请求直到测试主动取消。"""
        started.set()
        try:
            await asyncio.Event().wait()
            raise AssertionError("请求不应正常结束")
        finally:
            stopped.set()

    class Transport(httpx.MockTransport):
        """观察传输层的关闭顺序。"""

        async def aclose(self) -> None:
            """确认在途请求已回收。"""
            assert stopped.is_set()
            closed.set()
            await super().aclose()

    task = asyncio.create_task(
        run_traffic(
            TrafficConfig(duration=0, rps=0.1),
            transport=Transport(wait_for_cancel),
            stop=asyncio.Event() if with_stop else None,
            on_result=results.append,
            emit=reports.append,
        )
    )
    await asyncio.wait_for(started.wait(), timeout=2)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert closed.is_set()
    assert "汇总" in reports[-1] and "取消=1" in reports[-1]
    (result,) = results
    assert result.error == "cancelled" and result.status is None


async def test_stop_ends_wait_and_drains_inflight() -> None:
    """低频等待中也能停止调度，仍完整接收当前请求的结果并复用传入的订单池。"""
    workload = Workload(42, 1)
    stop, waiting, interrupted = asyncio.Event(), asyncio.Event(), asyncio.Event()
    results: list[RequestResult] = []

    async def block(delay: float) -> None:
        """模拟漫长的调度间隔，确认停止时唤醒并释放等待任务。"""
        waiting.set()
        try:
            await asyncio.Event().wait()
        finally:
            interrupted.set()

    async def reply(request: httpx.Request) -> httpx.Response:
        """结束调度后才返回订单，验证停止事件不会取消在途请求。"""
        await waiting.wait()
        stop.set()
        await interrupted.wait()
        return paid(request)

    async with asyncio.timeout(2):
        stats = await run_traffic(
            TrafficConfig(rps=0.01, duration=0, query_ratio=1),
            stop=stop,
            workload=workload,
            sleep=block,
            transport=httpx.MockTransport(reply),
            on_result=results.append,
            emit=lambda _: None,
        )
    assert stats.checkout.count == 1 and not stats.checkout.failures
    (result,) = results
    assert result.request_id == f"traffic-{workload.run_id}-1"
    assert result.endpoint == "checkout" and result.status == 200
    assert workload.next_request().endpoint == "query"


async def test_preexisting_stop_prevents_dispatch() -> None:
    """已收到停止请求时不产生首笔业务写入。"""
    stop = asyncio.Event()
    stop.set()
    stats = await run_traffic(
        TrafficConfig(duration=0),
        stop=stop,
        transport=httpx.MockTransport(paid),
        emit=lambda _: None,
    )
    assert stats.checkout.count == stats.query.count == stats.skipped == 0


async def test_deadline_waits_for_last_request_up_to_timeout() -> None:
    """停止调度后，在途请求仍受整次请求超时限制，超时计入汇总。"""
    clock, released = Clock(), asyncio.Event()

    async def unresponsive(request: httpx.Request) -> httpx.Response:
        """传输层自身不报告超时，由外层 asyncio 超时取消。"""
        try:
            await asyncio.Event().wait()
            raise AssertionError("阻塞的请求不应返回回执")
        finally:
            released.set()

    stats = await run_traffic(
        TrafficConfig(rps=1, duration=0.5, timeout=0.01),
        clock=clock,
        sleep=clock.sleep,
        emit=lambda _: None,
        transport=httpx.MockTransport(unresponsive),
    )
    assert released.is_set()
    assert stats.checkout.count == 1 and stats.checkout.errors == {"timeout": 1}


async def test_successful_queries_continue_when_checkout_fails() -> None:
    """新结账暂时失败不影响查询已支付的订单，恢复后继续生成新订单。"""
    clock = Clock()
    receipts: dict[str, dict[str, object]] = {}
    calls: list[str] = []

    def respond(request: httpx.Request) -> httpx.Response:
        """第一笔订单成功，之后部分请求遭遇网关超时。"""
        calls.append(request.method)
        if request.method == "GET":
            oid = request.url.path.split("/")[-1]
            return httpx.Response(200, json=receipts[oid])
        if 1 < len(calls) <= 15:
            return httpx.Response(504)
        reply = paid(request)
        body = reply.json()
        receipts[body["order_id"]] = body
        return reply

    stats = await run_traffic(
        TrafficConfig(rps=5, duration=6, query_ratio=0.5),
        clock=clock,
        sleep=clock.sleep,
        emit=lambda _: None,
        transport=httpx.MockTransport(respond),
    )
    assert len(calls) == 30 and "GET" in calls[1:15]
    assert stats.query.count == calls.count("GET") and stats.query.failures == 0
    assert stats.checkout.statuses[504] == calls[1:15].count("POST") > 0
    assert stats.checkout.statuses[200] == len(receipts) > 1
