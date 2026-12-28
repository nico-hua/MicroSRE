"""通过 HTTP 验证单会话访问、输出边界、失败和中断。"""

import asyncio
from concurrent.futures import ThreadPoolExecutor
from threading import Event
from unittest.mock import Mock

import httpx
import pytest
from fastapi.testclient import TestClient

from microsre.agent.loop import AgentLoop
from microsre.agent.messages import AgentResult, Message, ToolCall
from microsre.api.app import create_app
from microsre.config import AgentConfig
from microsre.llm.exceptions import (
    ContextWindowExceededError,
    LLMAuthenticationError,
    LLMTimeoutError,
)
from microsre.session import Session, SessionError, SessionManager
from microsre.tools.registry import ToolRegistry
from tests.fakes import FakeLLM, make_agent, saved_messages

URL = "/v1/messages"


@pytest.mark.parametrize(
    "payload",
    [
        {},
        {"message": None},
        {"message": True},
        {"message": 3},
        {"message": " \n "},
        {"message": "private-marker", "session": "secret"},
        ["private-marker"],
    ],
)
def test_strict_message(payload: object) -> None:
    """校验错误不回显请求内容，也不触发调查。"""
    agent = Mock(spec=AgentLoop)
    with TestClient(create_app(agent)) as client:
        response = client.post(URL, json=payload)
    assert response.status_code == 422 and "private-marker" not in response.text
    agent.run.assert_not_called()


def test_response_filter_and_last_round() -> None:
    """只返回清理后的业务内容，达到轮数时仍持久化完整批次。"""
    model = FakeLLM(
        Message(role="assistant", content="<think>private</think>说明 token=private"),
        Message(
            role="assistant",
            content="不应返回",
            tool_calls=[ToolCall(tool_call_id="x", name="unknown")],
        ),
    )
    loop = make_agent(model, registry=ToolRegistry([]), config=AgentConfig(max_steps=1))
    with TestClient(create_app(loop)) as client:
        answer = client.post(URL, json={"message": "  原文\n "})
        assert answer.json() == {
            "stop_reason": "final_answer",
            "final_answer": "说明 token=[已隐藏]",
        }
        assert model.histories[0][-1].content == "  原文\n "
        assert client.post(URL, json={"message": "追问"}).json() == {"stop_reason": "max_steps"}
        assert saved_messages()[-1].tool_result.error_code == "unknown_tool"
        assert client.delete("/v1/session").content == b""
        assert not SessionManager().path.exists()


@pytest.mark.parametrize(
    ("error", "status"),
    [
        (LLMTimeoutError, 504),
        (LLMAuthenticationError, 502),
        (ContextWindowExceededError, 422),
        (SessionError, 500),
        (RuntimeError, 500),
    ],
)
def test_error_releases_session(error: type[Exception], status: int) -> None:
    """异常不返回内部信息，失败后仍可再次发送和清空。"""
    loop = Mock(spec=AgentLoop)
    loop.run.side_effect = [error("private-marker"), AgentResult(stop_reason="max_steps")]
    loop.clear_session.side_effect = [SessionError("private-marker"), None]
    with TestClient(create_app(loop)) as client:
        response = client.post(URL, json={"message": "排查"})
        assert response.status_code == status and "private-marker" not in response.text
        assert client.post(URL, json={"message": "继续"}).status_code == 200
        response = client.delete("/v1/session")
        assert response.status_code == 500 and "private-marker" not in response.text
        assert client.delete("/v1/session").status_code == 204


def test_conflict_during_save(monkeypatch: pytest.MonkeyPatch) -> None:
    """调查已经结束但尚未提交时，发送和清空必须同时拒绝。"""
    saving, release = Event(), Event()
    sessions = SessionManager()
    save = sessions.save

    def blocked(session: Session) -> None:
        """在实际写盘前暂停。"""
        saving.set()
        assert release.wait(5)
        save(session)

    monkeypatch.setattr(sessions, "save", blocked)
    model = FakeLLM(Message(role="assistant", content="完成"))
    loop = make_agent(model, registry=ToolRegistry(), session_manager=sessions)
    with TestClient(create_app(loop)) as client, ThreadPoolExecutor(1) as pool:
        pending = pool.submit(client.post, URL, json={"message": "调查"})
        try:
            assert saving.wait(5)
            assert client.post(URL, json={"message": "第二次"}).status_code == 409
            assert client.delete("/v1/session").status_code == 409
        finally:
            release.set()
        assert pending.result(timeout=5).status_code == 200
        assert len(model.histories) == 1 and len(saved_messages()) == 2
        assert client.delete("/v1/session").status_code == 204


@pytest.mark.asyncio
async def test_cancelled_waiter_cannot_release_worker_lock() -> None:
    """取消等待 HTTP 响应时，仍由执行同步调查的工作线程释放会话。"""
    started, release, finished = Event(), Event(), Event()

    def blocking_run(message: str) -> AgentResult:
        """独立于请求协程结束同步调用。"""
        started.set()
        assert release.wait(5)
        finished.set()
        return AgentResult(stop_reason="max_steps")

    loop = Mock(spec=AgentLoop)
    loop.run.side_effect = blocking_run
    transport = httpx.ASGITransport(app=create_app(loop))
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        request = asyncio.create_task(client.post(URL, json={"message": "调查"}))
        try:
            assert await asyncio.to_thread(started.wait, 5)
            request.cancel()
            with pytest.raises(asyncio.CancelledError):
                await request
            assert (await client.delete("/v1/session")).status_code == 409
        finally:
            release.set()
        assert await asyncio.to_thread(finished.wait, 5)
        async with asyncio.timeout(5):
            while (await client.delete("/v1/session")).status_code == 409:
                await asyncio.sleep(0)
        loop.clear_session.assert_called_once()
