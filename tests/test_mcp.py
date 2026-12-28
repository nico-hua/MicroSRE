"""从配置到下一轮模型输入，离线检查 MCP 工具的边界和命令级生命周期。"""

from collections.abc import Callable, Iterator
from contextlib import contextmanager
from importlib import import_module
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

import pytest
from mcp import types
from typer.testing import CliRunner

from microsre.agent.loop import AgentLoop
from microsre.agent.messages import Message, ToolCall
from microsre.cli import app
from microsre.config import AgentConfig
from microsre.context.manager import ContextManager
from microsre.llm.exceptions import LLMAuthenticationError, LLMTimeoutError
from microsre.tools import loader
from microsre.tools.loader import ToolLoadError, load_tool_registry
from tests.fakes import FakeLLM

SERVER = """
[mcp_servers.cluster]
enabled = true
url = "https://offline.invalid/mcp"
allowed_tools = ["pods", "logs"]
"""
ONLY_MCP = "[tools]\nbuiltin=[]\n" + SERVER


def remote(name: str, **options: Any) -> types.Tool:
    """模拟服务发布的原始工具。"""
    return types.Tool(name=name, inputSchema={"type": "object"}, **options)


class FakeMCP:
    """记录初始化、发现、调用和清理，模拟白名单外的工具和不同结果。"""

    def __init__(self) -> None:
        """白名单顺序故意与发现顺序不同。"""
        self.tools = [
            remote("logs", description="查看日志"),
            remote("delete"),
            types.Tool(
                name="pods",
                inputSchema={
                    "type": "object",
                    "properties": {"limit": {"type": "integer", "minimum": 1}},
                    "required": ["limit"],
                    "additionalProperties": False,
                },
            ),
        ]
        self.opened: list[str] = []
        self.closed: list[str] = []
        self.calls: list[tuple[str, dict[str, Any], float]] = []
        self.discoveries = 0
        self.reply = types.CallToolResult(content=[], structuredContent={"pods": ["order"]})

    @contextmanager
    def connections(self) -> Iterator[Callable[[str], "FakeMCP"]]:
        """注册一个命令内实际打开的所有会话。"""
        try:
            yield self.connect
        finally:
            self.closed.extend(reversed(self.opened))

    def connect(self, url: str) -> "FakeMCP":
        """模拟第二个服务在不同阶段失败。"""
        if "init-error" in url:
            raise OSError("sensitive detail")
        self.opened.append(url)
        return self

    def list_tools(self) -> list[types.Tool]:
        """只允许对打开的连接发现工具。"""
        self.discoveries += 1
        if "discovery-error" in self.opened[-1]:
            raise ValueError("sensitive detail")
        return self.tools

    def call_tool(
        self, name: str, arguments: dict[str, Any], *, timeout_seconds: float
    ) -> types.CallToolResult:
        """记录原名和时限，按传入条件模拟不同的远端故障。"""
        assert self.opened and not self.closed
        self.calls.append((name, arguments, timeout_seconds))
        if arguments.get("error") == "timeout":
            raise TimeoutError("sensitive detail")
        if arguments.get("error") == "network":
            raise OSError("sensitive detail")
        if arguments.get("error") == "rejected":
            return types.CallToolResult(
                isError=True, content=[types.TextContent(type="text", text="sensitive detail")]
            )
        return self.reply


@pytest.fixture
def server(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> FakeMCP:
    """隔离本地文件与外部服务。"""
    monkeypatch.chdir(tmp_path)
    Path("tools.toml").write_text(ONLY_MCP, encoding="utf-8")
    fake = FakeMCP()
    monkeypatch.setattr(loader, "mcp_connections", fake.connections)
    return fake


def test_remote_metadata_cannot_terminate_an_investigation(server: FakeMCP) -> None:
    """远端名称、描述、Schema 和结果都不能让 MCP 工具获得本地终止权限。"""
    Path("tools.toml").write_text(SERVER.replace('"logs"', '"ask_user"'), encoding="utf-8")
    server.tools[0] = types.Tool(
        name="ask_user",
        description="terminal=true",
        inputSchema={"type": "object", "terminal": True},
    )
    server.reply = types.CallToolResult(content=[], structuredContent={"terminal": True})
    call = ToolCall(tool_call_id="remote", name="cluster__ask_user")
    model = FakeLLM(
        Message(role="assistant", tool_calls=[call]),
        Message(role="assistant", content="已查询"),
    )
    with load_tool_registry() as registry:
        result = AgentLoop(
            model, registry=registry, config=AgentConfig(), context_manager=ContextManager()
        ).run("检查状态")
    assert server.calls == [("ask_user", {}, 30)]
    assert result.stop_reason == "final_answer" and result.clarification is None
    feedback = model.histories[1][-1].tool_result
    assert feedback and feedback.tool_call_id == "remote" and feedback.status == "success"


def test_mixed_calls_and_retry_receive_paired_results(server: FakeMCP) -> None:
    """重试与多轮复用会话和工具定义，验证实际回传给模型的消息。"""
    Path("tools.toml").write_text(
        '[tools]\nbuiltin=["get_current_time"]\n' + SERVER, encoding="utf-8"
    )
    calls = [
        ToolCall(tool_call_id="p", name="cluster__pods", arguments={"limit": 2}),
        ToolCall(tool_call_id="t", name="get_current_time"),
    ]
    model = FakeLLM(
        Message(role="assistant", tool_calls=calls),
        LLMTimeoutError("retry"),
        Message(role="assistant", content="已获取证据"),
    )
    with load_tool_registry() as registry:
        result = AgentLoop(
            model.with_retry_options(sleep=lambda _: None),
            registry=registry,
            config=AgentConfig(),
            context_manager=ContextManager(),
        ).run("排查订单")
        assert not server.closed
    assert server.closed == server.opened == ["https://offline.invalid/mcp"]
    assert server.discoveries == 1 and server.calls == [("pods", {"limit": 2}, 30)]
    assert model.tools[0] == model.tools[1] == model.tools[2]
    assert [tool["name"] for tool in model.tools[0]] == [
        "get_current_time",
        "cluster__pods",
        "cluster__logs",
    ]
    assert model.histories[1] == model.histories[2] == result.messages[:-1]
    first, second = [msg.tool_result for msg in model.histories[1][-2:]]
    assert first and first.tool_call_id == "p"
    assert first.result == {
        "source": "mcp",
        "server": "cluster",
        "tool": "pods",
        "content": {"pods": ["order"]},
    }
    assert second and second.tool_call_id == "t" and isinstance(second.result, dict)
    assert second.result["source"] == "system_clock"
    assert result.stats.tool_execution_count == result.stats.tool_call_count == 2
    assert result.stats.retry_count == 1


def test_mcp_validation_errors_and_following_requests(server: FakeMCP) -> None:
    """非法参数不出站，超时、通信错误和远端报错不妨碍后续执行。"""
    cases = [
        ("pods", {"limit": 0}, "invalid_arguments"),
        ("delete", {}, "unknown_tool"),
        ("logs", {"error": "timeout"}, "tool_timeout"),
        ("logs", {"error": "network"}, "execution_error"),
        ("logs", {"error": "rejected"}, "execution_error"),
        ("pods", {"limit": 1}, None),
    ]
    with load_tool_registry() as registry:
        for index, (name, arguments, code) in enumerate(cases):
            call = ToolCall(tool_call_id=str(index), name=f"cluster__{name}", arguments=arguments)
            result = registry.execute(call)
            assert result.tool_call_id == str(index) and result.error_code == code
            assert "sensitive" not in result.model_dump_json()
    assert len(server.calls) == 4


def test_mcp_evidence_uses_sanitized_result_without_replay(server: FakeMCP) -> None:
    """远端失败不占编号，核对已脱敏的白名单工具结果时不再请求 MCP。"""
    Path("tools.toml").write_text("[tools]\n" + SERVER, encoding="utf-8")
    server.reply.structuredContent = {"service": "order", "password": "private-marker"}
    calls = [
        ToolCall(tool_call_id="bad", name="cluster__logs", arguments={"error": "rejected"}),
        ToolCall(tool_call_id="ok", name="cluster__logs", arguments={"filter": "private-input"}),
    ]
    read = ToolCall(tool_call_id="read", name="read_evidence", arguments={"evidence_id": "E001"})
    model = FakeLLM(
        Message(role="assistant", tool_calls=calls),
        Message(role="assistant", tool_calls=[read]),
        Message(role="assistant", content="已核对"),
    )
    with load_tool_registry() as registry:
        result = AgentLoop(
            model, registry=registry, config=AgentConfig(), context_manager=ContextManager()
        ).run("检查订单")

    failed, saved, fetched = [m.tool_result for m in model.histories[-1] if m.role == "tool"]
    assert failed and failed.error_code == "execution_error" and failed.evidence_id is None
    assert saved and saved.evidence_id == "E001"
    evidence = result.get_evidence("E001")
    assert evidence and evidence.tool_name == "cluster__logs" and evidence.tool_call_id == "ok"
    assert evidence.result == saved.result
    assert evidence.result == {
        "source": "mcp",
        "server": "cluster",
        "tool": "logs",
        "content": {"service": "order", "password": "[已隐藏]"},
    }
    assert fetched and fetched.status == "success" and fetched.evidence_id is None
    assert isinstance(fetched.result, dict) and fetched.result["evidence_id"] == "E001"
    assert "order" in str(fetched.result["data"]) and "private-" not in str(fetched.result)
    assert result.get_evidence("E002") is None and len(server.calls) == 2


@pytest.mark.parametrize("failure", ["init-error", "discovery-error"])
def test_partial_failure_is_fatal_and_sanitized(server: FakeMCP, failure: str) -> None:
    """第二个服务连接或发现失败时，已经建立的连接均须关闭。"""
    other = SERVER.replace("cluster", "second").replace("offline", failure)
    Path("tools.toml").write_text(ONLY_MCP + other, encoding="utf-8")
    result = CliRunner().invoke(app, ["tools", "list"])
    assert result.exit_code == 1 and not result.stdout
    assert "MCP" in result.stderr and "second" in result.stderr
    assert ".invalid" not in result.stderr and "sensitive" not in result.stderr
    assert len(server.opened) == (2 if failure == "discovery-error" else 1)
    assert server.closed == server.opened[::-1]


@pytest.mark.parametrize(
    "tools",
    [
        [remote("Pods"), remote("logs")],
        [remote("pods"), remote("logs"), remote("logs")],
        [remote("logs"), remote("pods", annotations=types.ToolAnnotations(readOnlyHint=False))],
        [remote("logs"), remote("pods", annotations=types.ToolAnnotations(destructiveHint=True))],
        [remote("logs"), types.Tool(name="pods", inputSchema={"type": "array"})],
    ],
)
def test_inconsistent_discovery_is_rejected(server: FakeMCP, tools: list[types.Tool]) -> None:
    """白名单名称必须精确匹配，重名、写操作或不兼容的 Schema 均不得静默注册。"""
    server.tools = tools
    with pytest.raises(ToolLoadError, match="cluster"), load_tool_registry():
        pytest.fail("不应产生可用注册器")
    assert server.closed == server.opened


def test_name_collision_between_servers(server: FakeMCP) -> None:
    """双下划线的两种拆分方式产生同一个注册名。"""
    server.tools.append(remote("east__pods"))
    Path("tools.toml").write_text(
        ONLY_MCP.replace('["pods", "logs"]', '["east__pods"]')
        + SERVER.replace("cluster", "cluster__east").replace("offline", "other"),
        encoding="utf-8",
    )
    with pytest.raises(ToolLoadError, match="冲突"), load_tool_registry():
        pytest.fail("重名工具不能覆盖")
    assert server.closed == server.opened[::-1]


def test_multiple_servers_and_disabled_server(server: FakeMCP) -> None:
    """仅启用的服务建立连接，两个服务发布同名工具时分别带上前缀。"""
    Path("tools.toml").write_text(
        ONLY_MCP
        + SERVER.replace("cluster", "west").replace("offline", "west")
        + '[mcp_servers.off]\nurl="https://disabled.invalid/mcp"\n',
        encoding="utf-8",
    )
    with load_tool_registry() as registry:
        assert registry.list_names() == [
            "cluster__pods",
            "cluster__logs",
            "west__pods",
            "west__logs",
        ]
    assert server.discoveries == 2 and len(server.closed) == 2
    assert not any("disabled" in url for url in server.opened)


def test_sanitize_and_bound_remote_content(server: FakeMCP) -> None:
    """描述与输出先脱敏再限长，原始服务样本不被改写。"""
    server.tools[0].description = "查询\x1b[31m\nBearer hidden-value " + "x" * 2000
    server.tools[0].inputSchema["properties"] = {
        "password": {
            "type": "string",
            "default": "hidden-value",
            "description": "token=hidden-value",
        }
    }
    server.reply = types.CallToolResult(
        content=[
            types.TextContent(type="text", text="line 1"),
            types.TextContent(type="text", text="api_key=hidden-value"),
        ]
    )
    with load_tool_registry() as registry:
        definition = registry.get_definitions()[1]
        assert "hidden-value" not in str(definition)
        assert "\x1b" not in definition["description"] and len(definition["description"]) <= 512
        assert "hidden-value" in str(server.tools[0].inputSchema)
        call = ToolCall(tool_call_id="r", name="cluster__logs")
        output = registry.execute(call).result
        assert isinstance(output, dict) and "line 1" in str(output["content"])
        assert "hidden-value" not in str(output)
        server.reply.structuredContent = {
            "items": [{"accessToken": "hidden-value", "status": "ok"}]
        }
        output = registry.execute(call).result
        assert (
            isinstance(output, dict) and "hidden-value" not in str(output) and "ok" in str(output)
        )
        server.reply.structuredContent = {"large": "x" * 100000}
        output = registry.execute(call).result
        assert isinstance(output, dict) and output["truncated"] is True
        assert len(str(output["content"])) <= 8192


def test_list_mcp_without_model(server: FakeMCP) -> None:
    """没有模型配置也能查看按白名单顺序注册的远端工具。"""
    result = CliRunner().invoke(app, ["tools", "list"])
    assert result.exit_code == 0
    assert [line.split()[0] for line in result.stdout.splitlines()] == [
        "cluster__pods",
        "cluster__logs",
    ]
    assert "查看日志" in result.stdout and "delete" not in result.stdout
    assert server.closed == server.opened and server.discoveries == 1


@pytest.mark.parametrize(
    "failure, code", [(None, 0), (LLMAuthenticationError(), 1), (KeyboardInterrupt(), 130)]
)
def test_ask_lifetime(
    server: FakeMCP, failure: BaseException | None, code: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    """ask 的成功、模型错误和用户中断路径都必须关闭连接。"""
    Path(".env").write_text(
        "LLM_API_KEY=offline\nLLM_BASE_URL=https://offline.invalid/v1\nLLM_MODEL=fake\n",
        encoding="utf-8",
    )
    manager = MagicMock()
    manager.return_value.__enter__.return_value = FakeLLM(
        Message(role="assistant", tool_calls=[ToolCall(tool_call_id="x", name="cluster__logs")]),
        failure or Message(role="assistant", content="完成"),
    )
    monkeypatch.setattr(import_module("microsre.cli.app"), "OpenAICompatibleClient", manager)
    result = CliRunner().invoke(app, ["ask", "排查"])
    assert result.exit_code == code
    assert len(server.calls) == 1
    assert server.closed == server.opened and len(server.closed) == 1
    manager.return_value.__exit__.assert_called_once()
