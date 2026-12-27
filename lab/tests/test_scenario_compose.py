"""通过内存中的 Docker 命令响应验证演练边界，不连接真实引擎。"""

import asyncio
import json
from unittest.mock import AsyncMock, Mock

import pytest

from lab.scenarios import compose
from lab.scenarios.compose import Compose, ComposeError

_PROJECT = "test-37"
_HOST = "npipe:////./pipe/dockerDesktopLinuxEngine"
_EXPORTERS = ("postgres-exporter", "redis-exporter")
_SERVICES = ("gateway", "order", "payment", "postgres", "redis", "tempo", *_EXPORTERS)


class Docker:
    """模拟固定项目的 Compose 查询与容器状态变化。"""

    def __init__(self) -> None:
        """提供应用、存储，以及运行中但无健康探针的追踪和数据库监控服务。"""
        self.rows: dict[str, list[object]] = {}
        self.binding = {"HostIp": "127.0.0.1", "HostPort": "18337"}
        for n, service in enumerate(_SERVICES):
            self.rows[service] = [
                f"{n:064x}",
                _PROJECT,
                service,
                str(compose._FILE),
                str(compose._FILE.parent),
                "False",
                "running",
                "" if service in ("tempo", *_EXPORTERS) else "healthy",
                {"8000/tcp": [self.binding]} if service == "gateway" else {},
            ]
        self.changes: list[tuple[str, str]] = []

    async def __call__(self, *args: str) -> str:
        """校验引擎、项目和配置参数，按子命令返回选定容器的元数据。"""
        if args[0] == "context":
            return _HOST
        assert args[:2] == ("--host", _HOST)
        if args[2] == "container":
            assert args[3:5] == ("inspect", "--format")
            assert ".Config.Env" not in args[5] and ".State.Health.Log" not in args[5]
            return "\n".join(json.dumps(row) for row in self.rows.values() if row[0] in args[6:])
        assert args[2:7] == ("compose", "-f", str(compose._FILE), "-p", _PROJECT)
        if args[7] == "ps":
            assert args[8:10] == ("--all", "--quiet")
            names = args[10:] or tuple(self.rows)
            return "\n".join(str(self.rows[name][0]) for name in names)
        operation, name = args[7], args[-1]
        assert operation in {"start", "stop"}
        self.changes.append((operation, name))
        self.rows[name][6:8] = ["exited", ""] if operation == "stop" else ["running", "healthy"]
        return ""


@pytest.fixture
def docker(monkeypatch: pytest.MonkeyPatch) -> Docker:
    """隔离宿主机环境变量，替换所有 Docker 调用。"""
    stub = Docker()
    monkeypatch.delenv("DOCKER_HOST", raising=False)
    monkeypatch.setattr(compose, "_docker", stub)
    return stub


@pytest.mark.parametrize("project", ["", "microsre-lab", "a b", "-p", "X", "../a", "a;echo"])
def test_forbidden_project(project: str) -> None:
    """默认项目和会改变命令含义的名字在启动进程前就被拒绝。"""
    with pytest.raises(ValueError):
        Compose(project, "redis")


@pytest.mark.parametrize("target", ["gateway", "db", "redis --all", "payment-1", *_EXPORTERS])
def test_forbidden_target(target: str) -> None:
    """仅能选择注入白名单中的服务。"""
    with pytest.raises(ValueError):
        Compose(_PROJECT, target)


@pytest.mark.asyncio
@pytest.mark.parametrize("target", ["redis", "postgres", "payment"])
async def test_pinned_project_and_idempotent_restore(docker: Docker, target: str) -> None:
    """有 Exporter 时仍只启停指定目标，启动完成后不重复启动，端口来自实际映射。"""
    lab = Compose(_PROJECT, target)
    assert await lab.preflight() == 18337
    await lab.restore()
    await lab.stop()
    assert lab.needs_restore and docker.changes == [("stop", target)]
    assert all(docker.rows[name][6] == "running" for name in _EXPORTERS)
    await lab.restore()
    await lab.restore()
    assert not lab.needs_restore
    assert docker.changes == [("stop", target), ("start", target)]
    assert lab.manual_command == (
        f"docker compose --env-file lab/.env -f lab/compose.yaml -p {_PROJECT} start {target}"
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("name", _EXPORTERS)
async def test_exporter_state_checked_before_injection(docker: Docker, name: str) -> None:
    """Exporter 不是注入目标，但异常初态或预检后的退出仍应阻止注入。"""
    lab = Compose(_PROJECT, "redis")
    docker.rows[name][6] = "exited"
    with pytest.raises(ComposeError, match="未运行"):
        await lab.preflight()
    docker.rows[name][6] = "running"
    await lab.preflight()
    docker.rows[name][6] = "exited"
    with pytest.raises(ComposeError, match="变更"):
        await lab.stop()
    assert not lab.needs_restore and not docker.changes


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "host", ["ssh://remote", "tcp://127.0.0.1:2375", "npipe:////remote/pipe/d"]
)
async def test_nonlocal_engine_rejected(monkeypatch: pytest.MonkeyPatch, host: str) -> None:
    """远程引擎和可转发的 TCP 端口均不允许用于停止服务。"""
    monkeypatch.setenv("DOCKER_HOST", host)
    monkeypatch.delenv("DOCKER_CONTEXT", raising=False)
    command = AsyncMock()
    monkeypatch.setattr(compose, "_docker", command)
    with pytest.raises(ComposeError):
        await Compose(_PROJECT, "payment").preflight()
    command.assert_not_called()


@pytest.mark.asyncio
async def test_remote_context_wins_over_host(monkeypatch: pytest.MonkeyPatch) -> None:
    """本地套接字不能掩盖显式选中的远程 Docker 上下文。"""
    monkeypatch.setenv("DOCKER_HOST", _HOST)
    monkeypatch.setenv("DOCKER_CONTEXT", "remote")
    command = AsyncMock(return_value="ssh://remote")
    monkeypatch.setattr(compose, "_docker", command)
    with pytest.raises(ComposeError, match="仅支持"):
        await Compose(_PROJECT, "payment").preflight()
    command.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "index,value",
    [
        (0, "not-an-id"),
        (1, "other"),
        (2, "order"),
        (3, "/tmp/compose.yaml"),
        (4, "/tmp"),
        (5, "True"),
        (6, "exited"),
        (7, "unhealthy"),
        (7, ""),
    ],
)
async def test_wrong_owner_or_initial_state(docker: Docker, index: int, value: str) -> None:
    """同名服务归属、实例唯一性和健康状态都需核对。"""
    docker.rows["redis"][index] = value
    lab = Compose(_PROJECT, "redis")
    with pytest.raises(ComposeError):
        await lab.preflight()
    assert not lab.needs_restore and not docker.changes


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "field,value", [("HostIp", "0.0.0.0"), ("HostPort", "0"), ("HostPort", "x")]
)
async def test_gateway_must_be_loopback(docker: Docker, field: str, value: str) -> None:
    """禁止向不明端口发送业务流量。"""
    docker.binding[field] = value
    with pytest.raises(ComposeError):
        await Compose(_PROJECT, "redis").preflight()
    assert not docker.changes


@pytest.mark.asyncio
async def test_revalidate_before_stop_and_restore(docker: Docker) -> None:
    """预检后不接管已停止的服务，注入后不操作同名替换容器。"""
    lab = Compose(_PROJECT, "postgres")
    await lab.preflight()
    docker.rows["postgres"][6] = "exited"
    with pytest.raises(ComposeError):
        await lab.stop()
    assert not lab.needs_restore and not docker.changes
    docker.rows["postgres"][6] = "running"
    await lab.stop()
    docker.rows["postgres"][0] = "b" * 64
    with pytest.raises(ComposeError):
        await lab.restore()
    assert lab.needs_restore and docker.changes == [("stop", "postgres")]


@pytest.mark.asyncio
async def test_interrupt_during_stop(docker: Docker, monkeypatch: pytest.MonkeyPatch) -> None:
    """中断时等待引擎完成停机，防止过早读取到 running 并错过恢复。"""
    sent, finish = asyncio.Event(), asyncio.Event()
    lab = Compose(_PROJECT, "payment")
    await lab.preflight()

    async def delayed(*args: str) -> str:
        """让停止命令在取消后才改变容器状态。"""
        if "stop" in args:
            sent.set()
            await finish.wait()
        return await docker(*args)

    async def inject() -> None:
        """模拟调度器始终执行的恢复逻辑。"""
        try:
            await lab.stop()
        finally:
            await lab.restore()

    monkeypatch.setattr(compose, "_docker", delayed)
    task = asyncio.create_task(inject())
    await asyncio.wait_for(sent.wait(), timeout=2)
    task.cancel()
    await asyncio.sleep(0)
    assert not task.done() and lab.needs_restore
    finish.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert not lab.needs_restore
    assert docker.changes == [("stop", "payment"), ("start", "payment")]


@pytest.mark.asyncio
async def test_stop_must_be_confirmed(docker: Docker, monkeypatch: pytest.MonkeyPatch) -> None:
    """外部命令成功退出但未真正停机时，不进入故障阶段，也不重复启动服务。"""
    lab = Compose(_PROJECT, "redis")
    await lab.preflight()

    async def ignored(*args: str) -> str:
        """模拟守护进程未执行停止操作。"""
        return "" if "stop" in args else await docker(*args)

    monkeypatch.setattr(compose, "_docker", ignored)
    with pytest.raises(ComposeError, match="无法确认"):
        await lab.stop()
    await lab.restore()
    assert not lab.needs_restore and not docker.changes


@pytest.mark.asyncio
async def test_uncertain_stop_and_health_timeout(
    docker: Docker, monkeypatch: pytest.MonkeyPatch
) -> None:
    """命令超时不代表停止失败，恢复还需经过健康检查。"""
    lab = Compose(_PROJECT, "payment")
    await lab.preflight()

    async def stalled(*args: str) -> str:
        """模拟引擎已经执行操作但未返回停止回执，重启后探针一直失败。"""
        result = await docker(*args)
        if "stop" in args:
            raise ComposeError("命令超时")
        if "start" in args:
            docker.rows["payment"][7] = "starting"
        return result

    monkeypatch.setattr(compose, "_docker", stalled)
    monkeypatch.setattr(compose, "_HEALTH_TIMEOUT", 0)
    with pytest.raises(ComposeError, match="命令超时"):
        await lab.stop()
    assert lab.needs_restore
    with pytest.raises(ComposeError, match="恢复健康超时"):
        await lab.restore()
    assert lab.needs_restore
    docker.rows["payment"][7] = "healthy"
    await lab.restore()
    assert not lab.needs_restore
    assert docker.changes == [("stop", "payment"), ("start", "payment")]


@pytest.mark.asyncio
@pytest.mark.parametrize("interrupt", [False, True])
async def test_command_cleanup(monkeypatch: pytest.MonkeyPatch, interrupt: bool) -> None:
    """超时和中断都回收子进程，不输出错误正文或加载宿主机配置。"""
    process = Mock(returncode=None, wait=AsyncMock())
    process.communicate = AsyncMock(
        side_effect=asyncio.CancelledError if interrupt else TimeoutError
    )
    launch = AsyncMock(return_value=process)
    monkeypatch.setattr(asyncio, "create_subprocess_exec", launch)
    monkeypatch.setenv("LAB_POSTGRES_PASSWORD", "private-marker")
    monkeypatch.setenv("COMPOSE_ENV_FILES", "private-marker")
    monkeypatch.setenv("DOCKER_CONTEXT", "unused-context")
    with pytest.raises(asyncio.CancelledError if interrupt else ComposeError):
        await compose._docker("--host", _HOST, "compose", "ps")
    assert launch.call_args.args == ("docker", "--host", _HOST, "compose", "ps")
    opts = launch.call_args.kwargs
    assert not opts.get("shell")
    assert opts["stderr"] == asyncio.subprocess.DEVNULL
    assert opts["env"]["COMPOSE_DISABLE_ENV_FILE"] == "1"
    assert "COMPOSE_ENV_FILES" not in opts["env"]
    assert "DOCKER_CONTEXT" not in opts["env"]
    assert opts["env"]["LAB_POSTGRES_PASSWORD"] != "private-marker"
    process.kill.assert_called_once()
    process.wait.assert_awaited_once()


@pytest.mark.asyncio
async def test_command_failure_safe(monkeypatch: pytest.MonkeyPatch) -> None:
    """Docker 返回失败时不回显可能包含凭据的命令输出。"""
    process = Mock(returncode=1, communicate=AsyncMock(return_value=(b"private-marker", None)))
    monkeypatch.setattr(asyncio, "create_subprocess_exec", AsyncMock(return_value=process))
    with pytest.raises(ComposeError) as exc:
        await compose._docker("context", "inspect")
    assert "private-marker" not in str(exc.value)
