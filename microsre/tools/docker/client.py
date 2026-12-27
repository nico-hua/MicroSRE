"""通过本机 Docker CLI 读取选定项目的容器快照及生命周期事件。"""

import json
import os
import re
import subprocess
import time
from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from typing import Any

from microsre.config.tools import validate_docker_project
from microsre.tools.base import ToolArgumentError
from microsre.tools.common.sanitize import clean_text
from microsre.tools.common.time import parse_utc, utc_now, validate_window

_MAX_OUTPUT = 1024 * 1024
_ID = re.compile("[0-9a-f]{64}")
SERVICE_PATTERN = r"^[a-zA-Z0-9][a-zA-Z0-9_.-]*$"
_ACTIONS = (
    "create",
    "start",
    "stop",
    "die",
    "restart",
    "kill",
    "oom",
    "health_status",
    "destroy",
    "pause",
    "unpause",
)
# 由 CLI 投影字段，不接收完整 inspect、健康检查日志或任意事件属性。
_INSPECT = (
    "[{{json .Id}},{{json .Name}},"
    '{{json (index .Config.Labels "com.docker.compose.project")}},'
    '{{json (index .Config.Labels "com.docker.compose.service")}},'
    '{{json (index .Config.Labels "com.docker.compose.oneoff")}},'
    '{{json .State.Status}},"{{with (index .State "Health")}}{{.Status}}{{end}}",'
    "{{json .RestartCount}},{{json .State.ExitCode}},{{json .State.OOMKilled}},"
    "{{json .State.StartedAt}},{{json .State.FinishedAt}}]"
)
_EVENTS = (
    '[{{.TimeNano}},{{json .Actor.ID}},{{json (index .Actor.Attributes "name")}},'
    '{{json (index .Actor.Attributes "com.docker.compose.project")}},'
    '{{json (index .Actor.Attributes "com.docker.compose.service")}},'
    '{{json (index .Actor.Attributes "com.docker.compose.oneoff")}},'
    '{{json .Action}},{{json (index .Actor.Attributes "exitCode")}},'
    '{{json (index .Actor.Attributes "signal")}}]'
)


class DockerError(RuntimeError):
    """容器查询失败，只向调用方传递安全的错误类型。"""


def _run_docker(command: list[str], timeout: float) -> str:
    """有界读取标准输出，超时、超限或中断时先回收进程再等待管道读取结束。"""
    deadline = time.monotonic() + timeout
    env = os.environ.copy()
    if command[1] == "--host":
        # 固定已验证的端点，避免上下文切换或环境覆盖实际查询的引擎。
        env.pop("DOCKER_HOST", None)
        env.pop("DOCKER_CONTEXT", None)

    # Windows 和 Unix 的匿名管道都可能阻塞。读取线程只读有界字节，进程由调用线程管理。
    with (
        ThreadPoolExecutor(max_workers=1) as reader,
        subprocess.Popen(
            command,
            shell=False,
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
        ) as process,
    ):
        try:
            assert process.stdout is not None
            output = reader.submit(process.stdout.read, _MAX_OUTPUT + 1)
            data = output.result(timeout=deadline - time.monotonic())
            if len(data) > _MAX_OUTPUT:
                raise DockerError
            if process.wait(timeout=deadline - time.monotonic()) != 0:
                raise DockerError
            return data.decode("utf-8")
        finally:
            if process.poll() is None:
                process.kill()
                process.wait()


def _rows(output: str, width: int) -> Iterator[list[Any]]:
    """校验逐行 JSON 投影的结构，拒绝将异常输出解释成空结果。"""
    for line in output.splitlines():
        try:
            row = json.loads(line)
        except (ValueError, RecursionError):
            raise DockerError from None
        if not isinstance(row, list) or len(row) != width:
            raise DockerError
        yield row


def _filters(project: str, service: str | None) -> list[str]:
    """仅传递固定标签名和经过校验的精确值，不允许自定义表达式。"""
    args = ["--filter", f"label=com.docker.compose.project={project}"]
    if service is not None:
        if not re.fullmatch(SERVICE_PATTERN, service):
            raise ToolArgumentError(hint="请填写合法的 Compose 服务名。")
        args.extend(["--filter", f"label=com.docker.compose.service={service}"])
    return args


def _identity(fields: list[Any], project: str, service: str | None) -> dict[str, str] | None:
    """按当前记录自身的标签复核归属，历史事件无需关联仍然存在的容器。"""
    cid, name, owner, actual, oneoff = fields
    if not all(isinstance(field, str) for field in fields) or not _ID.fullmatch(cid):
        raise DockerError
    if owner != project or oneoff.lower() != "false" or (service and service != actual):
        return None
    name = name.removeprefix("/")
    if not re.fullmatch(SERVICE_PATTERN, actual) or not re.fullmatch(SERVICE_PATTERN, name):
        raise DockerError
    return {"container_id": cid, "name": clean_text(name), "service": clean_text(actual)}


def _state_time(value: object) -> str | None:
    """将 Docker 零时间映射为空，保留有效时间的原始小数秒精度。"""
    if value == "" or value is None:
        return None
    try:
        parsed = parse_utc(value)
    except ToolArgumentError:
        raise DockerError from None
    return None if parsed == datetime.min.replace(tzinfo=UTC) else str(value)


def _state(fields: list[Any]) -> dict[str, Any]:
    """丢弃运行中容器的占位退出码，健康检查未设置时保持未知。"""
    state, health, restarts, code, oom, started, finished = fields
    if (
        state not in ("created", "running", "paused", "restarting", "removing", "exited", "dead")
        or health not in ("", "none", "starting", "healthy", "unhealthy", None)
        or type(restarts) is not int
        or restarts < 0
        or type(code) is not int
        or type(oom) is not bool
    ):
        raise DockerError
    finished_at = _state_time(finished)
    return {
        "state": state,
        "health": None if health in ("", "none") else health,
        "restart_count": restarts,
        "exit_code": code if finished_at and state in ("exited", "dead", "restarting") else None,
        "oom_killed": oom,
        "started_at": _state_time(started),
        "finished_at": finished_at,
    }


def _epoch_ns(value: datetime) -> int:
    """以整数复核窗口边界，避免浮点时间戳吞掉临近边界的事件。"""
    delta = value - datetime(1970, 1, 1, tzinfo=UTC)
    return (delta // timedelta(microseconds=1)) * 1000


def _event(fields: list[Any]) -> dict[str, Any] | None:
    """仅识别生命周期动作，忽略可能含命令文本的其他动作。"""
    action, code, signal = fields
    if not all(isinstance(value, str) for value in fields):
        raise DockerError
    event, _, health = action.partition(": ")
    if event not in _ACTIONS:
        return None
    if (
        (
            health
            and (event != "health_status" or health not in ("starting", "healthy", "unhealthy"))
        )
        or (code and not re.fullmatch(r"-?[0-9]{1,10}", code))
        or (signal and not re.fullmatch(r"[0-9]{1,3}|SIG[A-Z0-9]{1,12}", signal))
    ):
        raise DockerError
    return {
        "event": event,
        "exit_code": int(code) if code else None,
        "signal": signal or None,
        "health": health or None,
    }


class DockerClient:
    """每次查询独立核验本机端点，所有子命令共享这次调用的截止时间。"""

    def __init__(
        self,
        project: str,
        *,
        runner: Callable[[list[str], float], str] = _run_docker,
        monotonic: Callable[[], float] = time.monotonic,
    ) -> None:
        """仅保存本地配置和可注入的命令执行器，加载时不访问 Docker。"""
        self.project = validate_docker_project(project)
        self._runner = runner
        self._monotonic = monotonic

    def _run(self, deadline: float, *args: str) -> str:
        """按剩余秒数调用固定命令，禁止传递 CLI 原始错误正文。"""
        remaining = deadline - self._monotonic()
        if remaining <= 0:
            raise TimeoutError
        try:
            output = self._runner(["docker", *args], remaining)
        except (subprocess.TimeoutExpired, TimeoutError):
            raise TimeoutError from None
        except (OSError, UnicodeError, subprocess.SubprocessError):
            raise DockerError from None
        if self._monotonic() >= deadline:
            raise TimeoutError
        return output

    def _endpoint(self, deadline: float) -> str:
        """遵循显式上下文优先规则，只接受本机套接字或本机命名管道。"""
        host = os.getenv("DOCKER_HOST")
        if not host or os.getenv("DOCKER_CONTEXT"):
            host = self._run(
                deadline, "context", "inspect", "--format", "{{.Endpoints.docker.Host}}"
            )
            host = host.rstrip("\r\n")
        if not re.fullmatch(r"unix:///(?!/)[^\\?#%\s\x00-\x1f]+|npipe:////\./pipe/[\w.-]+", host):
            raise DockerError
        return host

    def list_containers(
        self, *, service: str | None, timeout_seconds: float
    ) -> list[dict[str, Any]]:
        """列出包括已停止实例在内的完整 ID，分批核对标签和容器状态。"""
        deadline = self._monotonic() + timeout_seconds
        filters = _filters(self.project, service)
        host = self._endpoint(deadline)
        ids = self._run(
            deadline,
            "--host",
            host,
            "container",
            "ls",
            "--all",
            "--no-trunc",
            *filters,
            "--format",
            "{{.ID}}",
        ).splitlines()
        if len(ids) != len(set(ids)) or not all(_ID.fullmatch(cid) for cid in ids):
            raise DockerError
        result = []
        # 限制每次 inspect 的参数列表长度，避免在 Windows 上超出命令行长度上限。
        for offset in range(0, len(ids), 100):
            batch = ids[offset : offset + 100]
            output = self._run(
                deadline,
                "--host",
                host,
                "container",
                "inspect",
                "--format",
                _INSPECT,
                *batch,
            )
            expected = set(batch)
            for row in _rows(output, 12):
                identity = _identity(row[:5], self.project, service)
                if row[0] not in expected:
                    raise DockerError
                expected.remove(row[0])
                if identity is not None:
                    result.append({**identity, **_state(row[5:])})
            if expected:
                raise DockerError
        return result

    def get_events(
        self,
        *,
        service: str | None,
        start: str,
        end: str,
        timeout_seconds: float,
        now: datetime | None = None,
    ) -> list[dict[str, Any]]:
        """查询已确定的历史窗口，从事件本身取证并按纳秒时间倒序排列。"""
        deadline = self._monotonic() + timeout_seconds
        first, last = parse_utc(start), parse_utc(end)
        validate_window(first, last, None)
        if last > (now or utc_now()):
            raise ToolArgumentError(hint="end 不能晚于当前时间，请指定历史区间。")
        since, until = _epoch_ns(first), _epoch_ns(last)
        filters = _filters(self.project, service)
        host = self._endpoint(deadline)
        for action in _ACTIONS:
            filters.extend(["--filter", f"event={action}"])
        output = self._run(
            deadline,
            "--host",
            host,
            "events",
            "--since",
            start,
            "--until",
            end,
            "--filter",
            "type=container",
            *filters,
            "--format",
            _EVENTS,
        )
        result = []
        for row in _rows(output, 9):
            identity = _identity(row[1:6], self.project, service)
            if identity is None:
                continue
            event = _event(row[6:])
            if event is None:
                continue
            nanos = row[0]
            if type(nanos) is not int or not 0 < nanos < 2**63:
                raise DockerError
            if not since <= nanos <= until:
                continue
            seconds, fraction = divmod(nanos, 1_000_000_000)
            stamp = datetime.fromtimestamp(seconds, UTC).strftime("%Y-%m-%dT%H:%M:%S")
            result.append({"timestamp": f"{stamp}.{fraction:09d}Z", **identity, **event})
        return sorted(result, key=lambda item: item["timestamp"], reverse=True)
