"""用模拟 HTTP 传输验证官方 SDK 的初始化、分页、调用和会话回收。"""

import asyncio
import json
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any
from unittest.mock import MagicMock

import httpx
import pytest
from mcp import ClientSession, types

from microsre.agent.messages import ToolCall
from microsre.tools.builtin.current_time import GetCurrentTime
from microsre.tools.mcp import client
from microsre.tools.mcp.adapter import MCPTool
from microsre.tools.mcp.client import mcp_connections
from microsre.tools.registry import ToolRegistry


@pytest.fixture
def http_calls(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    """只替换 HTTP 传输，保留官方 Streamable HTTP 和会话实现。"""
    calls: list[dict[str, Any]] = []

    async def respond(request: httpx.Request) -> httpx.Response:
        """响应初始化、两页工具定义和工具调用，验证会话标识复用。"""
        assert str(request.url) == "https://offline.invalid/mcp"
        if request.method != "POST":
            assert request.extensions["timeout"]["read"] == 30
        if request.method == "DELETE":
            calls.append({"method": "DELETE", "session": request.headers["mcp-session-id"]})
            return httpx.Response(204)
        if request.method == "GET":
            return httpx.Response(405)
        rpc = json.loads(request.content)
        calls.append(rpc)
        method = rpc["method"]
        if method == "tools/call":
            rpc["test_timeout"] = request.extensions["timeout"]
        result: dict[str, Any]
        if method == "initialize":
            result = {
                "protocolVersion": rpc["params"]["protocolVersion"],
                "capabilities": {"tools": {}},
                "serverInfo": {"name": "offline", "version": "1"},
            }
        else:
            assert request.headers.get("mcp-session-id") == "single-session"
            if method == "notifications/initialized":
                return httpx.Response(202)
            if method == "tools/list":
                second = rpc.get("params", {}).get("cursor") == "next"
                tool = {"name": "logs" if second else "pods", "inputSchema": {"type": "object"}}
                result = {"tools": [tool]}
                if not second:
                    result["nextCursor"] = "next"
            else:
                assert method == "tools/call"
                name = rpc["params"]["name"]
                if name == "network":
                    raise httpx.ConnectError("sensitive detail")
                if name == "timeout":
                    raise httpx.ReadTimeout("sensitive detail")
                if name == "gateway_timeout":
                    return httpx.Response(504)
                if name == "rpc":
                    error = {"code": rpc["params"]["arguments"]["code"], "message": "sensitive"}
                    return httpx.Response(
                        200, json={"jsonrpc": "2.0", "id": rpc["id"], "error": error}
                    )
                result = {"content": [{"type": "text", "text": "ok"}]}
        return httpx.Response(
            200,
            headers={"Mcp-Session-Id": "single-session"},
            json={"jsonrpc": "2.0", "id": rpc["id"], "result": result},
        )

    transport = httpx.MockTransport(respond)
    monkeypatch.setattr(
        httpx.AsyncHTTPTransport,
        "handle_async_request",
        staticmethod(transport.handle_async_request),
    )
    return calls


def test_sdk_roundtrip_reuses_http_session(http_calls: list[dict[str, Any]]) -> None:
    """完整分页且不为每次调用刷新列表，远端只见原名。"""
    with mcp_connections() as connect:
        connection = connect("https://offline.invalid/mcp")
        assert [item.name for item in connection.list_tools()] == ["pods", "logs"]
        for i in range(2):
            response = connection.call_tool("logs", {"index": i}, timeout_seconds=30)
            assert response.content == [types.TextContent(type="text", text="ok")]
        assert http_calls[-1]["method"] == "tools/call"

    assert [rpc["method"] for rpc in http_calls] == [
        "initialize",
        "notifications/initialized",
        "tools/list",
        "tools/list",
        "tools/call",
        "tools/call",
        "DELETE",
    ]
    assert http_calls[3]["params"] == {"cursor": "next"}
    assert http_calls[4]["params"] == {"name": "logs", "arguments": {"index": 0}}
    assert http_calls[5]["params"]["arguments"] == {"index": 1}
    assert http_calls[6]["session"] == "single-session"


def test_http_timeouts_are_per_request(http_calls: list[dict[str, Any]]) -> None:
    """工具时限同时抵达底层连接和读写，下一次请求使用自己的时限。"""
    with mcp_connections() as connect:
        connection = connect("https://offline.invalid/mcp")
        for seconds in (2.5, 30):
            connection.call_tool("logs", {}, timeout_seconds=seconds)
            assert set(http_calls[-1]["test_timeout"].values()) == {seconds}


@pytest.mark.parametrize("failure", [ValueError, KeyboardInterrupt])
def test_same_task_cleanup_on_failure(
    monkeypatch: pytest.MonkeyPatch, failure: type[BaseException]
) -> None:
    """多个服务用同一事件循环，各会话由原任务逆序释放，保留调用方异常。"""
    owners: dict[str, asyncio.Task[Any] | None] = {}
    closed = []

    @asynccontextmanager
    async def session(url: str) -> AsyncIterator[tuple[ClientSession, httpx.AsyncClient]]:
        """记录资源所有者并在退出时检查任务身份。"""
        owners[url] = asyncio.current_task()
        try:
            yield MagicMock(spec=ClientSession), MagicMock(spec=httpx.AsyncClient)
        finally:
            assert asyncio.current_task() is owners[url]
            closed.append(url)

    monkeypatch.setattr(client, "_open_session", session)
    with pytest.raises(failure, match="stop"):
        with mcp_connections() as connect:
            connect("one")
            connect("two")
            raise failure("stop")
    assert closed == ["two", "one"]
    assert len({task.get_loop() for task in owners.values() if task}) == 1


def test_cursor_cycle_is_rejected(
    http_calls: list[dict[str, Any]], monkeypatch: pytest.MonkeyPatch
) -> None:
    """拒绝重复游标，防止错误的服务器令发现永远无法结束。"""
    pages = []

    async def repeat(*args: Any, **kwargs: Any) -> types.ListToolsResult:
        """模拟每一页都返回同一游标。"""
        pages.append(kwargs)
        assert len(pages) <= 2
        return types.ListToolsResult(tools=[], nextCursor="again")

    monkeypatch.setattr(ClientSession, "list_tools", repeat)
    with mcp_connections() as connect:
        with pytest.raises(ValueError, match="游标"):
            connect("https://offline.invalid/mcp").list_tools()
    assert len(pages) == 2
    assert http_calls[-1]["method"] == "DELETE"


@pytest.mark.parametrize(
    "name,code",
    [
        ("timeout", "tool_timeout"),
        ("gateway_timeout", "tool_timeout"),
        ("network", "execution_error"),
    ],
)
def test_transport_failure_does_not_escape_cleanup(
    http_calls: list[dict[str, Any]], name: str, code: str
) -> None:
    """传输任务组异常终止时立即唤醒等待方，退出上下文时不再抛出底层异常。"""
    with mcp_connections() as connect:
        connection = connect("https://offline.invalid/mcp")
        tool = MCPTool("cluster", types.Tool(name=name, inputSchema={"type": "object"}), connection)
        setattr(tool, "timeout_seconds", 1.0)
        registry = ToolRegistry([tool, GetCurrentTime()])
        reply = registry.execute(ToolCall(tool_call_id="n", name=tool.name))
        assert reply.error_code == code and "sensitive" not in reply.model_dump_json()
        assert (
            registry.execute(ToolCall(tool_call_id="closed", name=tool.name)).error_code
            == "execution_error"
        )
        assert (
            registry.execute(ToolCall(tool_call_id="t", name="get_current_time")).status
            == "success"
        )
    assert sum(rpc["method"] == "tools/call" for rpc in http_calls) == 1


def test_rpc_error_classification_and_recovery(http_calls: list[dict[str, Any]]) -> None:
    """服务端错误映射到既有错误码，下一工具仍可复用当前连接。"""
    with mcp_connections() as connect:
        connection = connect("https://offline.invalid/mcp")
        tool = MCPTool(
            "cluster", types.Tool(name="rpc", inputSchema={"type": "object"}), connection
        )
        registry = ToolRegistry([tool])
        for code, expected in [
            (-32602, "invalid_arguments"),
            (408, "tool_timeout"),
            (-32603, "execution_error"),
        ]:
            call = ToolCall(tool_call_id=str(code), name=tool.name, arguments={"code": code})
            reply = registry.execute(call)
            assert reply.error_code == expected and reply.tool_call_id == str(code)
            assert "sensitive" not in reply.model_dump_json()
        logs = MCPTool(
            "cluster", types.Tool(name="logs", inputSchema={"type": "object"}), connection
        )
        assert logs.execute({}) == {
            "source": "mcp",
            "server": "cluster",
            "tool": "logs",
            "content": "ok",
        }
    assert http_calls[-1]["method"] == "DELETE"
