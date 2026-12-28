"""离线验证 Docker 配置、按需注册以及从故障日志回查容器的调查流程。"""

import json
from collections.abc import Iterator, Sequence
from pathlib import Path
from typing import Any
from unittest.mock import patch

import httpx
import pytest
from mcp import types
from typer.testing import CliRunner

from microsre.agent.loop import AgentLoop
from microsre.agent.messages import Message, ToolCall
from microsre.cli import app
from microsre.config import AgentConfig, DockerSettings, load_tool_settings
from microsre.context.manager import ContextManager
from microsre.tools.docker.client import DockerClient
from microsre.tools.loader import ToolLoadError, load_tool_registry
from microsre.tools.loki.client import LokiClient
from tests.fakes import BUILTIN_NAMES, FakeLLM

PROJECT = "4-lab_demo"
DOCKER = f'[docker]\nenabled=true\nproject="{PROJECT}"\n'
TOOLS = ["get_containers", "get_container_events"]


@pytest.fixture
def config_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Path]:
    """隔离工具配置，禁止启动真实 Docker 子进程。"""
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("COMPOSE_PROJECT_NAME", "unrelated")
    monkeypatch.setenv("DOCKER_ENABLED", "true")
    monkeypatch.delenv("DOCKER_HOST", raising=False)
    monkeypatch.delenv("DOCKER_CONTEXT", raising=False)
    with patch("subprocess.Popen", side_effect=FileNotFoundError) as popen:
        yield tmp_path / "tools.toml"
    popen.assert_not_called()


@pytest.mark.parametrize("config", [None, "[docker]", '[docker]\nproject="microsre-lab"'])
def test_disabled_by_default(config_file: Path, config: str | None) -> None:
    """未显式启用不创建客户端，环境变量不能开启数据源。"""
    if config is not None:
        config_file.write_text(config, encoding="utf-8")
    settings = load_tool_settings()
    assert isinstance(settings.docker, DockerSettings) and not settings.docker.enabled
    with patch("microsre.tools.loader.DockerClient") as create, load_tool_registry() as registry:
        assert registry.list_names() == BUILTIN_NAMES
        create.assert_not_called()


@pytest.mark.parametrize(
    "config",
    [
        "[docker]\nenabled=true",
        "[docker]\nenabled=1\nproject='demo'",
        "[docker]\nenabled='false'",
        "[docker]\nenabled=true\nproject=123",
        "[docker]\nenabled=true\nproject=''",
        "[docker]\nproject='  '",
        "[docker]\nproject='Private-marker'",
        "[docker]\nproject='-private-marker'",
        "[docker]\nproject='_private-marker'",
        "[docker]\nproject='a.b'",
        "[docker]\nproject='ok; private-marker'",
        DOCKER + "host='tcp://private-marker'",
        DOCKER + "timeout_seconds=120",
        "[tools.docker]",
        "[tools]\nbuiltin=['get_containers']",
        "[tools]\nbuiltin=['get_container_events']",
    ],
)
def test_invalid_docker_configuration(config_file: Path, config: str) -> None:
    """非法配置在初始化前被拒绝，终端不回显项目名或任意用户输入。"""
    config_file.write_text(config, encoding="utf-8")
    with patch("microsre.tools.loader.DockerClient") as create:
        result = CliRunner().invoke(app, ["tools", "list"])
    assert result.exit_code == 2 and "tools.toml" in result.stderr
    assert "private-marker" not in result.output.lower()
    create.assert_not_called()


@pytest.mark.parametrize(
    ("config", "expected"),
    [
        ("[tools]\nbuiltin=[]\n" + DOCKER, TOOLS),
        (DOCKER, [*BUILTIN_NAMES, *TOOLS]),
        (
            DOCKER + '[tempo]\nenabled=true\nurl="https://traces.invalid"\n',
            [*BUILTIN_NAMES, "search_traces", "get_trace", *TOOLS],
        ),
    ],
)
def test_list_without_docker(config_file: Path, config: str, expected: list[str]) -> None:
    """不同数据源按固定顺序注册，列出工具不依赖模型、Docker CLI 或守护进程。"""
    config_file.write_text(config, encoding="utf-8-sig")
    assert load_tool_settings().docker.project == PROJECT
    with (
        patch("microsre.tools.loader.DockerClient", wraps=DockerClient) as create,
        patch("microsre.cli.app.load_run_settings", side_effect=AssertionError),
    ):
        result = CliRunner().invoke(app, ["tools", "list"])
    create.assert_called_once_with(PROJECT)
    assert result.exit_code == 0 and PROJECT not in result.output
    assert [line.split()[0] for line in result.stdout.splitlines()] == expected


def test_register_before_mcp(config_file: Path) -> None:
    """两个 Docker 工具先于远程发现注册，项目名不会进入模型可修改的参数。"""
    config_file.write_text(
        DOCKER + "[mcp_servers.cluster]\nenabled=true\nurl='https://cluster.invalid/mcp'\n"
        "allowed_tools=['pods']\n",
        encoding="utf-8",
    )
    with patch("microsre.tools.loader.mcp_connections") as connections:
        connect = connections.return_value.__enter__.return_value
        connect.return_value.list_tools.return_value = [
            types.Tool(name="pods", inputSchema={"type": "object"})
        ]
        with load_tool_registry() as registry:
            assert registry.list_names() == [*BUILTIN_NAMES, *TOOLS, "cluster__pods"]
            definitions = {item["name"]: item for item in registry.get_definitions()}
            for name in TOOLS:
                definition = definitions[name]
                assert "project" not in definition["parameters"]["properties"]
                assert PROJECT not in str(definition)


def test_registration_failure(config_file: Path) -> None:
    """后一个工具初始化异常时不能返回半套注册信息。"""
    config_file.write_text(DOCKER, encoding="utf-8")
    with (
        patch("microsre.tools.loader.GetContainerEvents", side_effect=ValueError("private-marker")),
        pytest.raises(ToolLoadError, match="Docker") as captured,
        load_tool_registry(),
    ):
        pytest.fail("工具注册失败时不应进入调用方上下文")
    assert "private-marker" not in str(captured.value)


def _feedback(message: Message, call_id: str) -> dict[str, Any]:
    """检查回填消息的角色、请求标识和成功状态。"""
    result = message.tool_result
    assert message.role == "tool" and result and result.tool_call_id == call_id
    assert result.status == "success" and isinstance(result.result, dict)
    return result.result


def test_docker_evidence_keeps_empty_snapshots_and_event_window(config_file: Path) -> None:
    """区分容器查询失败与查无记录，历史为空时也保留窗口及有限保留标记。"""
    config_file.write_text("[tools]\n" + DOCKER, encoding="utf-8")
    window = {"start": "2025-01-01T00:00:00Z", "end": "2025-01-01T00:05:00Z"}

    def docker(command: list[str], timeout_seconds: float) -> str:
        """模拟查询单个服务失败，其余查询成功但无容器或事件。"""
        if command[1:3] == ["context", "inspect"]:
            return "unix:///var/run/docker.sock"
        if "label=com.docker.compose.service=order" in command:
            raise OSError("private-marker")
        return ""

    calls = [
        ToolCall(tool_call_id="bad", name="get_containers", arguments={"service": "order"}),
        ToolCall(tool_call_id="now", name="get_containers"),
        ToolCall(tool_call_id="past", name="get_container_events", arguments=window),
    ]
    model = FakeLLM(Message(role="assistant", tool_calls=calls))
    with (
        patch(
            "microsre.tools.loader.DockerClient", return_value=DockerClient(PROJECT, runner=docker)
        ),
        load_tool_registry() as registry,
    ):
        result = AgentLoop(
            model,
            registry=registry,
            config=AgentConfig(max_steps=1),
            context_manager=ContextManager(),
        ).run("核对容器和历史")

    failed = result.messages[-3].tool_result
    assert failed and failed.error_code == "execution_error" and failed.evidence_id is None
    assert "private-marker" not in failed.model_dump_json()
    current = _feedback(result.messages[-2], "now")
    past = _feedback(result.messages[-1], "past")
    assert past["history_limited"] and {key: past[key] for key in window} == window
    for key, call, payload in [("E001", calls[1], current), ("E002", calls[2], past)]:
        record = result.get_evidence(key)
        assert record and record.tool_name == call.name and record.tool_call_id == call.tool_call_id
        assert record.result == payload and payload["count"] == 0 and payload["data"] == []
    assert result.get_evidence("E003") is None


def test_agent_follows_loki_dependency(config_file: Path) -> None:
    """从 Loki 的直接依赖异常获取服务名，联合核对当前状态和同一窗口的历史事件。"""
    config_file.write_text(
        DOCKER + '[loki]\nenabled=true\nurl="https://logs.invalid"\n', encoding="utf-8"
    )
    window = {"start": "2025-01-01T00:00:00Z", "end": "2025-01-01T00:05:00Z"}
    query = '{service_name="payment"} | json | error_code="dependency_timeout"'

    def respond(request: httpx.Request) -> httpx.Response:
        """返回一次异常日志，来源服务和故障依赖需要区分。"""
        assert request.url.path == "/loki/api/v1/query_range"
        assert request.url.params["query"] == query
        line = '{"dependency":"redis","error_code":"dependency_timeout"}'
        stream = {"stream": {"service_name": "payment"}, "values": [["1735689660000000000", line]]}
        data = {"resultType": "streams", "result": [stream]}
        return httpx.Response(200, json={"status": "success", "data": data})

    def docker(command: list[str], timeout_seconds: float) -> str:
        """只在实际查询日志所指依赖及异常窗口时返回相应容器和历史事件。"""
        assert 0 < timeout_seconds <= 30
        if command[1:3] == ["context", "inspect"]:
            return "unix:///var/run/docker.sock"
        container_id = "a" * 64
        identity = [container_id, "lab-redis-1", PROJECT, "redis", "False"]
        if command[3:5] == ["container", "inspect"]:
            started = "2025-01-01T00:02:00Z"
            state = ["running", "healthy", 0, 0, False, started, "0001-01-01T00:00:00Z"]
            return json.dumps([*identity, *state])
        assert f"label=com.docker.compose.project={PROJECT}" in command
        assert "label=com.docker.compose.service=redis" in command
        if command[3:5] == ["container", "ls"]:
            return container_id
        assert command[3] == "events"
        assert command[command.index("--since") + 1] == window["start"]
        assert command[command.index("--until") + 1] == window["end"]
        return "\n".join(
            json.dumps([seconds * 10**9, *identity, action, "", ""])
            for seconds, action in [(1735689630, "stop"), (1735689720, "start")]
        )

    def check_dependency(history: Sequence[Message]) -> Message:
        """从实际回填中选取依赖及时间范围，同时请求两种容器证据。"""
        logs = _feedback(history[-1], "logs")
        assert logs["source"] == "loki"
        service = logs["data"][0]["line"]["dependency"]
        times = {key: logs[key] for key in window}
        current = ToolCall(
            tool_call_id="current", name="get_containers", arguments={"service": service}
        )
        past = ToolCall(
            tool_call_id="past",
            name="get_container_events",
            arguments={"service": service, **times},
        )
        return Message(role="assistant", tool_calls=[current, past])

    def answer(history: Sequence[Message]) -> Message:
        """确认已恢复的容器仍有停启记录，不能仅用重启次数排除历史停机。"""
        current = _feedback(history[-2], "current")
        past = _feedback(history[-1], "past")
        for result in (current, past):
            assert result["source"] == "docker" and result["project"] == PROJECT
        (row,) = current["data"]
        assert row["state"] == "running" and row["restart_count"] == 0
        events = past["data"]
        assert past["history_limited"] and not past["truncated"]
        assert all(event["container_id"] == row["container_id"] for event in events)
        assert [event["event"] for event in events] == ["start", "stop"]
        return Message(role="assistant", content=f"{row['service']} 当前运行，故障窗口内曾停止。")

    logs = ToolCall(tool_call_id="logs", name="query_loki", arguments={"query": query, **window})
    model = FakeLLM(Message(role="assistant", tool_calls=[logs]), check_dependency, answer)
    loki = LokiClient("https://logs.invalid", transport=httpx.MockTransport(respond))
    with (
        patch("microsre.tools.loader.LokiClient", return_value=loki),
        patch(
            "microsre.tools.loader.DockerClient", return_value=DockerClient(PROJECT, runner=docker)
        ),
        load_tool_registry() as registry,
    ):
        result = AgentLoop(
            model, registry=registry, config=AgentConfig(), context_manager=ContextManager()
        ).run("核对依赖超时前后的容器状态。")
    assert result.final_answer == "redis 当前运行，故障窗口内曾停止。"
    assert result.tool_call_count == result.stats.tool_execution_count == 3
    assert result.model_call_count == 3 and model.histories[-1] == result.messages[:-1]
