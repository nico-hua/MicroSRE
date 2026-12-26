"""在同一条流量任务中调度稳定窗口、停机和恢复。"""

import asyncio
import time
from collections.abc import Awaitable, Callable, Iterator
from contextlib import contextmanager
from dataclasses import replace
from pathlib import Path

import httpx

from lab.scenarios.compose import Compose, ComposeError
from lab.scenarios.definitions import Plan
from lab.scenarios.report import PHASES, Report
from lab.traffic.runner import run_traffic
from lab.traffic.workload import Workload

RUNS = Path(__file__).resolve().parents[1] / "runs"


class ReportWriteError(OSError):
    """写报告失败时仍将已知的恢复命令交给 CLI，不暴露操作系统错误正文。"""

    def __init__(self, manual_command: str | None) -> None:
        """只保留受控的命令，不透传任意异常附注。"""
        super().__init__("无法写入演练报告")
        self.manual_command = manual_command


@contextmanager
def _exclusive(directory: Path, project: str) -> Iterator[None]:
    """同一工作区的同一项目只允许一次演练，绝不移除别的进程持有的标记。"""
    lock = directory / f".{project}.lock"
    try:
        lock.touch(exist_ok=False)
    except FileExistsError:
        raise ComposeError("该项目已有演练标记，请核对运行中的演练和服务状态") from None
    try:
        yield
    finally:
        lock.unlink()


async def _check_gateway(port: int) -> None:
    """从已核对的回环映射直连 Gateway，拒绝重定向及错误服务。"""
    async with httpx.AsyncClient(timeout=3, trust_env=False, follow_redirects=False) as client:
        try:
            async with asyncio.timeout(5):
                response = await client.get(f"http://127.0.0.1:{port}/health")
                if response.status_code == 200 and response.json() == {
                    "service": "gateway",
                    "status": "ok",
                }:
                    return
        except (httpx.HTTPError, TimeoutError, ValueError):
            raise ComposeError("无法确认本机 Gateway 健康状态") from None
    raise ComposeError("本机映射端口未返回预期的 Gateway 健康响应")


async def _restore(compose: Compose, report: Report) -> None:
    """恢复必须完成状态确认。首次中断发生在恢复期间时也等待有界操作收尾。"""
    with report.restoration.measure():
        await compose.restore()


async def _exercise(
    compose: Compose,
    report: Report,
    workload: Workload,
    sleep: Callable[[float], Awaitable[None]],
) -> None:
    """保持相同的运行标识、订单池与连接池，故障窗口以确认停机为起点。"""
    plan = report.plan
    port = await compose.preflight()
    await _check_gateway(port)
    report.port = port
    config = replace(plan.traffic, port=port, duration=0)
    stop = asyncio.Event()

    async def drive() -> None:
        """流量意外结束时取消演练，禁止在失去流量观测后继续注入。"""
        await run_traffic(
            config,
            clock=report.clock,
            emit=lambda _: None,
            workload=workload,
            on_result=report.record,
            on_skip=report.skip,
            stop=stop,
        )
        if not stop.is_set():
            raise ComposeError("流量任务提前结束")

    async def stage(name: str, seconds: float) -> None:
        """用单调时钟等待稳定窗口结束，异常时也封闭该窗口。"""
        print(f"{PHASES[name]}阶段 {seconds:g} 秒", flush=True)
        with report.phase(name):
            await sleep(seconds)

    print(f"run_id={report.run_id}  Gateway=127.0.0.1:{port}", flush=True)
    async with asyncio.TaskGroup() as tasks:
        driving = tasks.create_task(drive())
        try:
            await stage("normal", plan.normal_seconds)
            # 任务已退出时，TaskGroup 的取消通知可能尚未送达。
            if driving.done():
                raise ComposeError("流量已停止，未注入故障")
            if not report.phases["normal"].healthy:
                report.message = "基线存在失败或缺少成功的结账、查单样本，未注入故障"
                return
            try:
                print(f"正在停止 {compose.target}", flush=True)
                with report.injection.measure():
                    await compose.stop()
                await stage("fault", plan.fault_seconds)
            finally:
                # 停机命令超时也可能已经生效，恢复责任由发出命令的一方标记。
                if compose.needs_restore:
                    restoring = asyncio.create_task(_restore(compose, report))
                    try:
                        await asyncio.shield(restoring)
                    except asyncio.CancelledError:
                        await restoring
                        raise
            await stage("recovery", plan.recovery_seconds)
        finally:
            stop.set()
    report.evaluate()


async def run_scenario(
    plan: Plan,
    *,
    directory: Path = RUNS,
    clock: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
) -> Report:
    """执行一次演练，即使中断或预检失败也保留已收集的统计和恢复结果。"""
    workload = Workload(plan.traffic.seed, plan.traffic.query_ratio)
    report = Report(plan, workload.run_id, clock)
    compose = Compose(plan.project, plan.scenario.target)
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / f"{report.run_id}.json"
    try:
        with _exclusive(directory, plan.project):
            try:
                await _exercise(compose, report, workload, sleep)
            except* ComposeError as errors:
                # TaskGroup 可能包装命令异常。仅展示 Compose 生成的安全错误。
                report.message = str(errors.exceptions[0])
    except ComposeError as exc:
        report.message = str(exc)
    except (asyncio.CancelledError, KeyboardInterrupt):
        report.status = "interrupted"
        report.message = "用户中断演练"
    except Exception:
        # 未知异常可能含请求内容或子进程输出，不能将原文写入报告。
        report.message = "演练执行异常，请检查流量和实验服务状态"
    if compose.needs_restore:
        report.status = "restore_failed"
        report.message = "无法确认目标服务已恢复健康，请核对原项目和容器后手动恢复"
        report.manual_command = compose.manual_command
    try:
        report.save(path)
    except OSError:
        raise ReportWriteError(report.manual_command) from None
    return report
