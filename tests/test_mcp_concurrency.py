"""保留真实 AnyIO portal，离线验证同轮工具的并发、串行和清理顺序。"""

import asyncio
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager, nullcontext
from threading import Event, Thread, current_thread
from typing import Any
from unittest.mock import MagicMock

import httpx
import pytest
from mcp import ClientSession, types
from pydantic import JsonValue

from microsre.agent.loop import AgentLoop
from microsre.agent.messages import Message, ToolCall
from microsre.config import AgentConfig
from microsre.context.manager import ContextManager
from microsre.tools.builtin.current_time import GetCurrentTime
from microsre.tools.mcp import client
from microsre.tools.mcp.adapter import MCPTool
from microsre.tools.mcp.client import MCPClient, mcp_connections
from microsre.tools.registry import ToolRegistry
from tests.fakes import FakeLLM


def offline_sessions(
    monkeypatch: pytest.MonkeyPatch, before_reply: Callable[[str], Awaitable[None]]
) -> list[str]:
    """替换 SDK 会话，记录同一事件循环中的请求起止和会话释放。"""
    events: list[str] = []

    async def respond(
        request: types.ClientRequest, *args: Any, **kwargs: Any
    ) -> types.CallToolResult:
        """在回复前同步参与并发测试的工具，阻塞上限仅用于防止死锁。"""
        assert isinstance(request.root, types.CallToolRequest)
        name = request.root.params.name
        events.append(f"{name}:start")
        await before_reply(name)
        events.append(f"{name}:end")
        return types.CallToolResult(content=[types.TextContent(type="text", text=name)])

    @asynccontextmanager
    async def open_session(url: str) -> AsyncIterator[tuple[ClientSession, httpx.AsyncClient]]:
        """每个连接都有独立会话，关闭仍经过真实 MCPClient 的持有任务。"""
        session = MagicMock(spec=ClientSession)
        session.send_request.side_effect = respond
        try:
            yield session, MagicMock(spec=httpx.AsyncClient)
        finally:
            events.append(f"{url}:close")

    monkeypatch.setattr(client, "_open_session", open_session)
    return events


def remote(server: str, name: str, connection: MCPClient) -> MCPTool:
    """以指定会话装配无参数只读工具。"""
    return MCPTool(server, types.Tool(name=name, inputSchema={"type": "object"}), connection)


def test_waiting_for_same_client_does_not_occupy_a_worker(monkeypatch: pytest.MonkeyPatch) -> None:
    """两个槽位必须先运行 A1 和 B1，不能让等待 A1 的 A2 占用第二个槽位。"""
    pair = asyncio.Barrier(2)

    async def synchronize(name: str) -> None:
        """两个会话的首个请求都抵达后才可返回。"""
        if name in {"logs", "status"}:
            await asyncio.wait_for(pair.wait(), timeout=5)

    events = offline_sessions(monkeypatch, synchronize)
    with mcp_connections() as connect:
        a, b = connect("a"), connect("b")
        # 不同本地前缀仍可共享同一客户端，分组不能依赖工具名或服务别名。
        tools = [remote("east", "logs", a), remote("alias", "pods", a), remote("east", "status", b)]
        registry = ToolRegistry(tools, max_concurrency=2)
        calls = [ToolCall(tool_call_id=str(i), name=t.name) for i, t in enumerate(tools)]
        results = registry.execute_batch(calls)

    assert [r.tool_call_id for r in results] == ["0", "1", "2"]
    assert [r.result["content"] for r in results if isinstance(r.result, dict)] == [
        "logs",
        "pods",
        "status",
    ]
    assert events.index("logs:end") < events.index("pods:start")
    assert events[-2:] == ["b:close", "a:close"]


@pytest.mark.parametrize("interrupt", [False, True])
def test_agent_mixes_mcp_and_builtin_before_cleanup(
    monkeypatch: pytest.MonkeyPatch, interrupt: bool
) -> None:
    """内置工具与远程请求重叠，即使中断也要等批次退出后才能释放会话。"""
    started, release = Event(), Event()
    workers: list[Thread] = []
    clock = GetCurrentTime()
    execute = clock.execute

    async def wait_for_clock(name: str) -> None:
        """让 MCP 持有请求，直到同步工具处理完毕。"""
        started.set()
        assert await asyncio.to_thread(release.wait, 5)

    def read_clock(arguments: dict[str, Any]) -> JsonValue:
        """只有远端请求进行中才允许本地调用结束或发出中断。"""
        workers.append(current_thread())
        try:
            assert started.wait(5)
            if interrupt:
                raise KeyboardInterrupt("stop")
            return execute(arguments)
        finally:
            release.set()

    monkeypatch.setattr(clock, "execute", read_clock)
    events = offline_sessions(monkeypatch, wait_for_clock)
    calls = [
        ToolCall(tool_call_id="r", name="east__logs"),
        ToolCall(tool_call_id="t", name=clock.name),
    ]
    model = FakeLLM(
        Message(role="assistant", tool_calls=calls), Message(role="assistant", content="完成")
    )
    expected = pytest.raises(KeyboardInterrupt, match="stop") if interrupt else nullcontext()
    with expected, mcp_connections() as connect:
        connection = connect("east")
        invoke = connection.call_tool

        def call_tool(*args: Any, **kwargs: Any) -> types.CallToolResult:
            """记录同步调用线程，避免把仍持有会话的 portal 线程误算成工作线程。"""
            workers.append(current_thread())
            return invoke(*args, **kwargs)

        monkeypatch.setattr(connection, "call_tool", call_tool)
        registry = ToolRegistry([remote("east", "logs", connection), clock], max_concurrency=2)
        try:
            AgentLoop(
                model, registry=registry, config=AgentConfig(), context_manager=ContextManager()
            ).run("排查支付服务")
        finally:
            assert events == ["logs:start", "logs:end"]
            assert len(set(workers)) == 2
            assert not any(worker.is_alive() for worker in workers)

    assert events[-1] == "east:close"
    if interrupt:
        assert len(model.histories) == 1
    else:
        results = [msg.tool_result for msg in model.histories[1] if msg.tool_result]
        assert [r.tool_call_id for r in results] == ["r", "t"]
        assert [r.result["source"] for r in results if isinstance(r.result, dict)] == [
            "mcp",
            "system_clock",
        ]
