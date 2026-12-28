"""通过真实注册器与离线命令执行器核对 Docker 的只读边界和结果语义。"""

import json
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from threading import Barrier
from typing import Any
from unittest.mock import Mock

import pytest
from pydantic import JsonValue

from microsre.agent.messages import ToolCall, ToolResult
from microsre.tools.docker.client import DockerClient
from microsre.tools.docker.tools import GetContainerEvents, GetContainers
from microsre.tools.registry import ToolRegistry, ToolRunState
from tests.fakes import FakeClock

_PROJECT = "microsre-lab"
_HOST = "unix:///var/run/docker.sock"
_NOW = datetime(2026, 1, 1, tzinfo=UTC)
_NS = 1_767_225_599_000_000_000
_ID = "a" * 64
_ZERO = "0001-01-01T00:00:00Z"
_START = "2025-12-31T23:56:00Z"
_END = "2025-12-31T23:59:59Z"
_LABELS = (_PROJECT, "cache", "False")
_RUNNING = ("running", "", 0, 0, False, _START, _ZERO)


@pytest.fixture(autouse=True)
def local_context(monkeypatch: pytest.MonkeyPatch) -> None:
    """不依赖开发机的 Docker CLI 设置。"""
    monkeypatch.delenv("DOCKER_HOST", raising=False)
    monkeypatch.delenv("DOCKER_CONTEXT", raising=False)


def registry(
    runner: Callable[[list[str], float], str],
    clock: Callable[[], datetime] = lambda: _NOW,
    monotonic: Callable[[], float] = lambda: 0.0,
) -> ToolRegistry:
    """两个工具共享命令执行器，工具时钟和子进程预算时钟均可控。"""
    client = DockerClient(_PROJECT, runner=runner, monotonic=monotonic)
    return ToolRegistry(
        [GetContainers(client, clock=clock), GetContainerEvents(client, clock=clock)]
    )


def containers(**kwargs: JsonValue) -> ToolCall:
    """构造状态查询。"""
    return ToolCall(name="get_containers", tool_call_id="c", arguments=kwargs)


def events(**kwargs: JsonValue) -> ToolCall:
    """构造事件查询。"""
    return ToolCall(name="get_container_events", tool_call_id="e", arguments=kwargs)


def success(result: ToolResult) -> dict[str, Any]:
    """确保两种查询都保留请求关联且只能返回有限的公开字段。"""
    assert result.status == "success" and isinstance(result.result, dict), result.error
    data = result.result
    assert data["source"] == "docker" and data["project"] == _PROJECT
    assert isinstance(data["result_type"], str) and isinstance(data["data"], list)
    assert result.tool_call_id == {"containers": "c", "container_events": "e"}[data["result_type"]]
    assert isinstance(data["truncated"], bool) and data["count"] == len(data["data"])
    encoded = json.dumps(data, ensure_ascii=False, separators=(",", ":"))
    assert len(encoded.encode("utf-8")) <= 16 * 1024 and "private-marker" not in encoded
    return data


def event(action: str, offset: int = 0, code: str = "", signal: str = "") -> list[Any]:
    """模拟 events 模板中的纳秒时间、身份、归属和动作字段。"""
    return [_NS + offset, _ID, "cache-1", *_LABELS, action, code, signal]


def lines(*rows: list[Any]) -> str:
    """每个实例或事件单独占一行。"""
    return "\n".join(json.dumps(row) for row in rows)


def test_snapshot_rechecks_labels_and_keeps_stopped_instances() -> None:
    """复核每个实例的归属，不把运行中占位退出码和空健康检查当成正常。"""
    ids = [f"{i:064x}" for i in range(1, 6)]
    rows = [
        [ids[0], "/cache-1", *_LABELS, *_RUNNING],
        [ids[1], "/cache-2", *_LABELS, "exited", "unhealthy", 2, 137, True, _START, _END],
        [ids[2], "/private-marker", _PROJECT + "2", "cache", "False", *_RUNNING],
        [ids[3], "/private-marker", _PROJECT, "cache2", "False", *_RUNNING],
        [ids[4], "/private-marker", _PROJECT, "cache", "True", *_RUNNING],
    ]
    run = Mock(side_effect=[_HOST, "\n".join(ids), lines(*rows)])
    snapshot = success(registry(run).execute(containers(service="cache")))
    assert snapshot["observed_at"] == "2026-01-01T00:00:00Z"
    assert not snapshot["truncated"] and snapshot["count"] == 2
    active, exited = sorted(snapshot["data"], key=lambda item: item["name"])
    assert active == {
        "container_id": ids[0],
        "name": "cache-1",
        "service": "cache",
        "state": "running",
        "health": None,
        "restart_count": 0,
        "exit_code": None,
        "oom_killed": False,
        "started_at": _START,
        "finished_at": None,
    }
    assert exited == {
        "container_id": ids[1],
        "name": "cache-2",
        "service": "cache",
        "state": "exited",
        "health": "unhealthy",
        "restart_count": 2,
        "exit_code": 137,
        "oom_killed": True,
        "started_at": _START,
        "finished_at": _END,
    }
    context, listing, inspect = [call.args[0] for call in run.call_args_list]
    assert context[:3] == ["docker", "context", "inspect"] and "--format" in context
    assert listing[:5] == ["docker", "--host", _HOST, "container", "ls"]
    assert "--all" in listing and "--format" in listing
    assert f"label=com.docker.compose.project={_PROJECT}" in listing
    assert "label=com.docker.compose.service=cache" in listing
    assert inspect[:5] == ["docker", "--host", _HOST, "container", "inspect"]
    assert all(cid in inspect for cid in ids)
    template = inspect[inspect.index("--format") + 1]
    for forbidden in (".Env", ".Mounts", ".Log", "json .Config.Labels", "json .State}}"):
        assert forbidden not in template


def test_events_are_independent_of_current_containers() -> None:
    """已移除容器仍可按标签回查，排除其他项目、临时任务、无关服务与非生命周期事件。"""
    rows = [
        event("create"),
        event("start", 2),
        event("stop", 1),
        event("kill", 3, signal="9"),
        event("oom", 4),
        event("die", 5, code="137"),
        event("restart", 6),
        event("health_status: healthy", 7),
        event("destroy", 8),
        event("exec_create: private-marker", 9),
    ]
    for index, label in [(3, _PROJECT + "2"), (4, "cache2"), (5, "True")]:
        other = event("start", 10)
        other[2], other[index] = "private-marker", label
        rows.append(other)
    run = Mock(side_effect=[_HOST, lines(*rows)])
    result = success(
        registry(run).execute(
            events(
                service="cache",
                start="2026-01-01T07:00:00+08:00",
                end="2026-01-01T08:00:00+08:00",
            )
        )
    )
    assert result["history_limited"] and not result["truncated"]
    assert result["start"] == "2025-12-31T23:00:00Z" and result["end"] == "2026-01-01T00:00:00Z"
    data = result["data"]
    assert [row["event"] for row in data] == [
        "destroy",
        "health_status",
        "restart",
        "die",
        "oom",
        "kill",
        "start",
        "stop",
        "create",
    ]
    assert data[0]["timestamp"] == "2025-12-31T23:59:59.000000008Z"
    assert all(row["container_id"] == _ID and row["service"] == "cache" for row in data)
    assert data[1]["health"] == "healthy" and data[0]["health"] is None
    assert data[3]["exit_code"] == 137 and data[0]["exit_code"] is None
    assert data[5]["signal"] == "9" and data[0]["signal"] is None
    assert run.call_count == 2
    command = run.call_args.args[0]
    assert command[:4] == ["docker", "--host", _HOST, "events"]
    assert "--format" in command and "type=container" in command
    assert f"label=com.docker.compose.project={_PROJECT}" in command
    assert "label=com.docker.compose.service=cache" in command
    assert command[command.index("--since") + 1] == result["start"]
    assert command[command.index("--until") + 1] == result["end"]


def test_event_clock_default_window_and_empty_history() -> None:
    """相对时间只在执行时计算，历史为空与本地截断分开表示。"""
    state = ToolRunState()
    clock = Mock(side_effect=[_NOW + timedelta(minutes=i) for i in range(3)])
    run = Mock(side_effect=[_HOST, ""] * 3)
    tools = registry(run, clock)
    clock.assert_not_called()
    for i in range(3):
        result = success(tools.execute(events(), state=state))
        assert result["history_limited"] and not result["data"] and not result["truncated"]
        assert result["start"] == f"2025-12-31T23:5{5 + i}:00Z"
        assert result["end"] == f"2026-01-01T00:0{i}:00Z"
    assert (
        tools.execute(events(window_minutes=5, limit=20), state=state).error_code
        == "duplicate_call"
    )
    assert clock.call_count == 3 and run.call_count == 6


def test_public_name_is_redacted_and_event_limit_defaults_to_twenty() -> None:
    """模拟名称中混入凭据形态的标记，核对允许返回的字段也会经过脱敏。"""
    name = "cache-sk-private-marker"
    current = [_ID, "/" + name, *_LABELS, *_RUNNING]
    rows = [event("start", i) for i in range(21)]
    for row in rows:
        row[2] = name
    tools = registry(Mock(side_effect=[_HOST, _ID, lines(current), _HOST, lines(*rows)]))
    snapshot = success(tools.execute(containers()))
    assert snapshot["data"][0]["name"].startswith("cache-")
    result = success(tools.execute(events()))
    assert result["count"] == 20 and result["truncated"]
    assert all(row["name"].startswith("cache-") for row in result["data"])


@pytest.mark.parametrize("limit", [2, 3, 100])
def test_sort_before_truncation(limit: int) -> None:
    """只在全局纳秒排序完成后取最新记录，恰好达到上限时没有截断。"""
    payload = lines(event("stop", 1), event("start", 3), event("die", 2))
    result = success(registry(Mock(side_effect=[_HOST, payload])).execute(events(limit=limit)))
    assert result["truncated"] is (limit < 3)
    assert [row["event"] for row in result["data"]] == ["start", "die", "stop"][:limit]


def test_recheck_event_window_before_limiting() -> None:
    """用纳秒复核绝对时间边界，窗口外的记录不占名额，也不应造成误报截断。"""
    output = lines(event("stop", 999), event("start", 1001), event("die", 2001))
    run = Mock(side_effect=[_HOST, output])
    call = events(start="2025-12-31T23:59:59.000001Z", end="2025-12-31T23:59:59.000002Z", limit=1)
    data = success(registry(run).execute(call))
    assert data["count"] == 1 and not data["truncated"]
    assert data["data"][0]["timestamp"] == "2025-12-31T23:59:59.000001001Z"


def test_direct_tool_calls_use_the_same_read_only_commands() -> None:
    """直接执行工具也只查询配置项目，传递各自超时且不要求模型连接。"""
    run = Mock(side_effect=[_HOST, "", _HOST, ""])
    client = DockerClient(_PROJECT, runner=run, monotonic=lambda: 0.0)
    snapshot = GetContainers(client, clock=lambda: _NOW).execute({})
    history = GetContainerEvents(client, clock=lambda: _NOW).execute({})
    assert isinstance(snapshot, dict) and snapshot["data"] == []
    assert isinstance(history, dict) and history["data"] == []
    for command in run.call_args_list:
        assert command.args[1] == 30.0
    for command in run.call_args_list[1::2]:
        assert f"label=com.docker.compose.project={_PROJECT}" in command.args[0]
        assert not any("label=com.docker.compose.service=" in arg for arg in command.args[0])


def test_result_size_preserves_complete_rows() -> None:
    """验证两种结果都按 UTF-8 大小保留完整记录。"""
    ids = [f"{n:064x}" for n in range(1, 101)]
    rows = [[cid, f"/cache-{i}", *_LABELS, *_RUNNING] for i, cid in enumerate(ids)]
    run = Mock(
        side_effect=[
            _HOST,
            "\n".join(ids),
            lines(*rows),
            _HOST,
            lines(*(event("start", i) for i in range(100))),
        ]
    )
    tools = registry(run)
    for call in [containers(), events(limit=100)]:
        result = success(tools.execute(call))
        assert result["truncated"] and 0 < result["count"] < 100
        assert all(len(row["container_id"]) == 64 and row["name"] for row in result["data"])


def test_oversize_project_cannot_bypass_empty_result_limit() -> None:
    """即使容器清单为空，也不能返回超出 16 KiB 的项目名。"""
    client = DockerClient("p" * 16384, runner=Mock(side_effect=[_HOST, ""]))
    reply = ToolRegistry([GetContainers(client)]).execute(containers())
    assert reply.error_code == "execution_error" and reply.result is None


@pytest.mark.parametrize(
    "call",
    [
        containers(service=""),
        containers(service="x y"),
        containers(service="--host"),
        containers(project="private-marker"),
        containers(host=_HOST),
        containers(command="exec"),
        containers(service="x;echo"),
        events(service=1),
        events(service="a/b"),
        events(filter="type=image"),
        events(timeout_seconds=600),
        events(window_minutes=True),
        events(window_minutes=0),
        events(window_minutes=61),
        events(limit=0),
        events(limit=101),
        events(limit="1"),
        events(limit=True),
        events(start=_START),
        events(end=_END),
        events(start=_START, end=_END, window_minutes=1),
        events(start=_END, end=_END),
        events(start=_START, end="2026-01-01T00:00:00.001Z"),
        events(start="2025-12-31T22:59:58Z", end=_END),
        events(start="2025-12-31T23:55:00", end=_END),
    ],
)
def test_reject_arguments_before_commands(call: ToolCall) -> None:
    """拒绝越权输入、空白服务、类型转换、无效或未来窗口，尤其不能持续监听。"""
    run = Mock(side_effect=AssertionError)
    assert registry(run).execute(call).error_code == "invalid_arguments"
    run.assert_not_called()


@pytest.mark.parametrize(
    "host",
    [
        "tcp://127.0.0.1:2375",
        "ssh://private-marker",
        "unix://server/run/docker.sock",
        "npipe:////remote/pipe/docker_engine",
        "unix:////remote/docker.sock",
        "unix:///run/docker.sock\n--tls",
    ],
)
def test_nonlocal_context(host: str) -> None:
    """即使上下文返回了地址，也只允许本机管道和套接字。"""
    run = Mock(return_value=host)
    reply = registry(run).execute(events())
    assert reply.error_code == "execution_error" and "private-marker" not in str(reply)
    run.assert_called_once()


def test_host_override(monkeypatch: pytest.MonkeyPatch) -> None:
    """远程覆盖地址不能被使用，本机命名管道在命令中显式固定。"""
    monkeypatch.setenv("DOCKER_HOST", "tcp://private-marker:2375")
    run = Mock(return_value="")
    tools = registry(run)
    assert tools.execute(containers()).error_code == "execution_error"
    run.assert_not_called()
    pipe = "npipe:////./pipe/docker_engine"
    monkeypatch.setenv("DOCKER_HOST", pipe)
    assert success(tools.execute(containers()))["count"] == 0
    run.assert_called_once()
    assert run.call_args.args[0][:5] == ["docker", "--host", pipe, "container", "ls"]


def test_remote_context_overrides_local_host(monkeypatch: pytest.MonkeyPatch) -> None:
    """显式远程上下文不能借本地 DOCKER_HOST 通过校验。"""
    monkeypatch.setenv("DOCKER_HOST", _HOST)
    monkeypatch.setenv("DOCKER_CONTEXT", "remote")
    run = Mock(return_value="ssh://private-marker")
    reply = registry(run).execute(containers())
    assert reply.error_code == "execution_error" and "private-marker" not in str(reply)
    run.assert_called_once()
    assert run.call_args.args[0][:3] == ["docker", "context", "inspect"]


@pytest.mark.parametrize(
    ("call", "output", "error"),
    [
        (containers(), ["--private-marker"], "execution_error"),
        (containers(), [_ID + "\n" + _ID], "execution_error"),
        (containers(), [_ID, ""], "execution_error"),
        (containers(), [_ID, "not json private-marker"], "execution_error"),
        (containers(), [_ID, lines(["b" * 64, "/other", *_LABELS, *_RUNNING])], "execution_error"),
        (
            containers(),
            [_ID, lines([_ID, "/cache", *_LABELS, *_RUNNING[:-1], "bad"])],
            "execution_error",
        ),
        (events(), [lines(["private-marker"])], "execution_error"),
        (events(), [lines(event("die", code="private-marker"))], "execution_error"),
        (events(), [lines(event("start", -_NS))], "execution_error"),
        (events(), [FileNotFoundError("private-marker")], "execution_error"),
        (events(), [PermissionError("private-marker")], "execution_error"),
        (containers(), [TimeoutError("private-marker")], "tool_timeout"),
    ],
)
def test_invalid_output_or_command_failure(call: ToolCall, output: list[Any], error: str) -> None:
    """拒绝不合法的容器标识、响应格式与命令错误，隐藏异常正文。"""
    run = Mock(side_effect=[_HOST, *output])
    reply = registry(run).execute(call)
    assert reply.error_code == error and reply.result is None and "private-marker" not in str(reply)
    assert run.call_count == len(output) + 1


@pytest.mark.parametrize("cost", [2, 16])
def test_shared_timeout(cost: int) -> None:
    """每一步扣除前面进程的用时，预算用尽后不再启动 inspect。"""
    clock = FakeClock()
    budgets = []
    created = [_ID, "/cache", *_LABELS, "created", "", 0, 0, False, _ZERO, _ZERO]
    replies = iter([_HOST, _ID, lines(created)])

    def run(command: list[str], timeout: float) -> str:
        """只推进模拟时钟，禁止真实等待。"""
        budgets.append(timeout)
        clock.sleep(cost)
        return next(replies)

    reply = registry(run, monotonic=clock).execute(containers())
    if cost == 2:
        assert budgets == [30, 28, 26]
        row = success(reply)["data"][0]
        assert row["started_at"] is None and row["finished_at"] is None
    else:
        assert budgets == [30, 14] and reply.error_code == "tool_timeout"


def test_concurrent_tools() -> None:
    """同一客户端的事件和容器查询可同时进入执行器，按原请求顺序回填。"""
    barrier = Barrier(2, timeout=5)

    def run(command: list[str], timeout: float) -> str:
        """两个查询必须在各自的非上下文命令处相遇。"""
        if command[1:3] == ["context", "inspect"]:
            return _HOST
        barrier.wait()
        return lines(event("die", code="1")) if "events" in command else ""

    current, history = registry(run).execute_batch([containers(), events()])
    assert success(current)["data"] == []
    assert success(history)["data"][0]["event"] == "die"
