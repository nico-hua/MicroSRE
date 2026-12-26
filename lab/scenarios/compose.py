"""仅对本机已启动且归属已核实的实验项目执行停止、启动操作。"""

import asyncio
import json
import os
import re
import subprocess
import sys
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path

_FILE = Path(__file__).resolve().parents[1] / "compose.yaml"
_TARGETS = frozenset({"redis", "postgres", "payment"})
_CORE = _TARGETS | {"gateway", "order"}
_COMMAND_TIMEOUT = 30
_HEALTH_TIMEOUT = 60

# 只取归属、状态和端口。避开环境变量、健康检查输出及其他可能含凭据的字段。
_INSPECT = (
    '[{{json .Id}},{{json (index .Config.Labels "com.docker.compose.project")}},'
    '{{json (index .Config.Labels "com.docker.compose.service")}},'
    '{{json (index .Config.Labels "com.docker.compose.project.config_files")}},'
    '{{json (index .Config.Labels "com.docker.compose.project.working_dir")}},'
    '{{json (index .Config.Labels "com.docker.compose.oneoff")}},'
    '{{json .State.Status}},"{{with (index .State "Health")}}{{.Status}}{{end}}",'
    "{{json .NetworkSettings.Ports}}]"
)


class ComposeError(RuntimeError):
    """供演练报告使用的安全错误，禁止附带子进程原始输出。"""


def validate_project(project: str) -> str:
    """只接受显式的合法 Compose 项目名，禁止操作默认项目。"""
    if not re.fullmatch("[a-z0-9][a-z0-9_-]*", project) or project == "microsre-lab":
        raise ValueError("请指定独立实验项目名，不能使用默认项目 microsre-lab")
    return project


async def _docker(*args: str) -> str:
    """异步运行 Docker CLI，限制等待时间，取消或超时后回收子进程。"""
    env = os.environ.copy()
    # 仅解析固定文件以管理已存在的容器，不加载任何 .env 或变更容器环境。
    env.update(COMPOSE_DISABLE_ENV_FILE="1", LAB_POSTGRES_PASSWORD="unused")
    env.pop("COMPOSE_ENV_FILES", None)
    if args[0] == "--host":
        env.pop("DOCKER_CONTEXT", None)
        env.pop("DOCKER_HOST", None)
    try:
        process = await asyncio.create_subprocess_exec(
            "docker",
            *args,
            env=env,
            # Ctrl+C 由演练主任务处理，避免停止命令先退出、引擎稍后才停机。
            creationflags=subprocess.CREATE_NEW_PROCESS_GROUP if sys.platform == "win32" else 0,
            start_new_session=sys.platform != "win32",
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
        )
        try:
            async with asyncio.timeout(_COMMAND_TIMEOUT):
                output, _ = await process.communicate()
        finally:
            if process.returncode is None:
                with suppress(ProcessLookupError):
                    process.kill()
                await asyncio.wait_for(process.wait(), timeout=5)
        if process.returncode:
            raise ComposeError("Docker 命令失败，请检查本机 Docker、Compose 及实验项目状态")
        return output.decode("utf-8").strip()
    except TimeoutError:
        raise ComposeError("Docker 命令执行超时") from None
    except (OSError, UnicodeError):
        raise ComposeError("无法执行 Docker 或读取其结果") from None


@dataclass(frozen=True)
class _Container:
    """记录本次核对所需的容器身份和状态。"""

    id: str
    state: str
    health: str
    port: int | None


def _gateway_port(ports: dict[str, list[dict[str, str]]]) -> int:
    """只使用实际绑定在 IPv4 回环地址上的唯一 Gateway HTTP 端口。"""
    (binding,) = ports["8000/tcp"]
    if binding["HostIp"] != "127.0.0.1":
        raise ComposeError("Gateway 未绑定本机 127.0.0.1")
    port = int(binding["HostPort"])
    if not 1 <= port <= 65535:
        raise ComposeError("Gateway 发布端口无效")
    return port


class Compose:
    """校验独立项目并锁定容器身份，仅管理场景的单个目标。"""

    def __init__(self, project: str, target: str) -> None:
        """初始化时不启动进程，不接受调用者指定配置路径或容器名。"""
        self.project = validate_project(project)
        if target not in _TARGETS:
            raise ValueError("演练目标不在允许范围内")
        self.target = target
        self.needs_restore = False
        self._host = ""
        self._original: dict[str, _Container] = {}

    @property
    def manual_command(self) -> str:
        """生成供用户核对实验项目后在仓库根目录执行的命令。"""
        return (
            "docker compose --env-file lab/.env -f lab/compose.yaml "
            f"-p {self.project} start {self.target}"
        )

    async def _compose(self, *args: str) -> str:
        """所有 Compose 调用都固定到已核对的本地引擎和仓库配置。"""
        return await _docker(
            "--host", self._host, "compose", "-f", str(_FILE), "-p", self.project, *args
        )

    async def _snapshot(self, *services: str) -> dict[str, _Container]:
        """逐容器核对项目、配置来源及唯一性，拒绝缺失或混杂的实例。"""
        ids = (await self._compose("ps", "--all", "--quiet", *services)).splitlines()
        if not ids or any(not re.fullmatch("[0-9a-f]{64}", cid) for cid in ids):
            raise ComposeError("未找到已启动的独立实验项目或目标服务")
        rows = await _docker(
            "--host", self._host, "container", "inspect", "--format", _INSPECT, *ids
        )
        result: dict[str, _Container] = {}
        try:
            for line in rows.splitlines():
                cid, project, name, path, cwd, oneoff, state, health, ports = json.loads(line)
                if (
                    project != self.project
                    or Path(path) != _FILE
                    or Path(cwd) != _FILE.parent
                    or oneoff != "False"
                    or not name
                    or name in result
                ):
                    raise ComposeError("容器归属与本仓库实验项目不符或服务存在多个实例")
                port = _gateway_port(ports) if name == "gateway" else None
                result[name] = _Container(cid, state, health, port)
            if sorted(c.id for c in result.values()) != sorted(ids):
                raise ComposeError("容器清单发生变化")
        except (ValueError, TypeError, KeyError):
            raise ComposeError("无法核实容器归属、状态或 Gateway 端口") from None
        return result

    async def preflight(self) -> int:
        """固定本地套接字，检查实验项目初始状态并返回实际端口。"""
        if self.needs_restore:
            raise ComposeError("请先恢复本次演练停止的服务")
        host = os.getenv("DOCKER_HOST")
        if not host or os.getenv("DOCKER_CONTEXT"):
            host = await _docker("context", "inspect", "--format", "{{.Endpoints.docker.Host}}")
        if not re.fullmatch(r"unix:///[^/].*|npipe:////\./pipe/[\w.-]+", host):
            raise ComposeError("仅支持通过本机 Unix 套接字或 Windows 命名管道运行演练")
        self._host = host
        containers = await self._snapshot()
        if not _CORE.issubset(containers):
            raise ComposeError("实验项目缺少必要的业务服务")
        for name, item in containers.items():
            if item.state != "running" or (
                (name in _CORE or item.health) and item.health != "healthy"
            ):
                raise ComposeError("实验项目存在未运行或不健康的服务")
        self._original = containers
        port = containers["gateway"].port
        assert port is not None
        return port

    async def _current(self) -> _Container:
        """停止或启动后确认仍然是预检时的同一目标，拒绝接管替换容器。"""
        items = await self._snapshot(self.target)
        if set(items) != {self.target} or items[self.target].id != self._original[self.target].id:
            raise ComposeError("目标容器已变更，请手动核实项目状态")
        return items[self.target]

    async def stop(self) -> None:
        """注入前复查状态，在发出命令前标记恢复责任，覆盖超时和中断。"""
        if not self._original or self.needs_restore or await self._snapshot() != self._original:
            raise ComposeError("项目或健康状态已变更，停止注入")
        self.needs_restore = True
        stopping = asyncio.create_task(self._compose("stop", "--timeout", "10", self.target))
        try:
            await asyncio.shield(stopping)
        except asyncio.CancelledError:
            # 等待已发出的有时限停止命令收尾，再交给外层 finally 核实状态并恢复。
            await asyncio.gather(stopping, return_exceptions=True)
            raise
        if (await self._current()).state != "exited":
            raise ComposeError("无法确认目标容器已停止")

    async def restore(self) -> None:
        """仅启动本次可能停止的原容器，等待健康检查成功后才清除恢复责任。"""
        if not self.needs_restore:
            return
        item = await self._current()
        if item.state == "exited":
            await self._compose("start", self.target)
        elif item.state != "running":
            raise ComposeError("目标容器状态异常，无法自动恢复")
        try:
            async with asyncio.timeout(_HEALTH_TIMEOUT):
                while True:
                    item = await self._current()
                    if item.state == "running" and item.health == "healthy":
                        self.needs_restore = False
                        return
                    await asyncio.sleep(1)
        except TimeoutError:
            raise ComposeError("等待目标服务恢复健康超时") from None
