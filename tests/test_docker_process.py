"""以短命的本地 Python 子进程代替 Docker，验证真实管道的边界与回收。"""

import subprocess
import sys
from concurrent.futures import Future
from typing import Any
from unittest.mock import patch

import pytest

from microsre.agent.messages import ToolCall
from microsre.tools.docker.client import DockerClient
from microsre.tools.docker.tools import GetContainers
from microsre.tools.registry import ToolRegistry

_PIPE = "npipe:////./pipe/docker_engine"
_WAIT = "import threading; threading.Event().wait(5)"
_OVERFLOW = "import sys; sys.stdout.buffer.write(b'x' * (1024**2 + 1)); sys.stdout.flush(); "


@pytest.mark.parametrize(
    ("script", "error"),
    [
        ("pass", None),
        ("import sys; sys.stderr.write('private-marker'); sys.exit(1)", "execution_error"),
        ("import sys; sys.stdout.buffer.write(b'\\xff')", "execution_error"),
        (_WAIT, "tool_timeout"),
        (_OVERFLOW + _WAIT, "execution_error"),
        (_WAIT, "interrupt"),
    ],
)
def test_process_lifecycle(monkeypatch: pytest.MonkeyPatch, script: str, error: str | None) -> None:
    """覆盖正常退出、命令失败、坏编码、读超时、超限和中断后真实进程的回收。"""
    monkeypatch.delenv("DOCKER_CONTEXT", raising=False)
    monkeypatch.setenv("DOCKER_HOST", _PIPE)
    children: list[subprocess.Popen[bytes]] = []
    popen = subprocess.Popen

    def start(command: list[str], **options: Any) -> subprocess.Popen[bytes]:
        """校验生产执行器的命令和管道设置，仅替换要启动的可执行程序。"""
        assert command[:5] == ["docker", "--host", _PIPE, "container", "ls"]
        assert options["shell"] is False
        assert "DOCKER_HOST" not in options["env"] and "DOCKER_CONTEXT" not in options["env"]
        assert options["stdin"] == options["stderr"] == subprocess.DEVNULL
        assert options["stdout"] == subprocess.PIPE
        child = popen([sys.executable, "-I", "-c", script], **options)
        children.append(child)
        return child

    class ProcessProbe(GetContainers):
        """使用较短的工具时限验证阻塞读取，防止测试长时间等待。"""

        timeout_seconds = 0.1 if error == "tool_timeout" else 3.0

    registry = ToolRegistry([ProcessProbe(DockerClient("example"))])
    call = ToolCall(name="get_containers", tool_call_id="snapshot", arguments={})
    with patch("microsre.tools.docker.client.subprocess.Popen", side_effect=start):
        if error == "interrupt":
            with (
                patch.object(Future, "result", side_effect=KeyboardInterrupt),
                pytest.raises(KeyboardInterrupt),
            ):
                registry.execute(call)
        else:
            reply = registry.execute(call)
            assert reply.error_code == error and "private-marker" not in str(reply)
            assert (reply.status == "success") == (error is None)

    (child,) = children
    assert child.returncode is not None and child.stdout is not None and child.stdout.closed
    if error in ("tool_timeout", "interrupt") or script.startswith(_OVERFLOW):
        assert child.returncode != 0
