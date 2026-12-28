"""验证请求上下文是历史的唯一写入点，并独立导出会话。"""

from unittest.mock import Mock

import pytest

from microsre.agent.messages import Message, ToolCall, ToolResult
from microsre.config import AgentConfig
from microsre.context.compression import ToolResultCompressor
from microsre.context.manager import ContextManager
from microsre.session.manager import SessionError, SessionManager
from microsre.session.session import Session
from microsre.tools.base import describe_tool
from tests.fakes import FakeLLM, FakeTool


def test_history_and_input_isolation_and_estimate_cache() -> None:
    """缓存只估算新增后缀和变化的定义，修改请求副本不影响缓存或会话。"""
    estimator = Mock()
    estimator.estimate.return_value = 1
    original = Session(
        messages=[
            Message(role="user", content="旧问题"),
            Message(role="assistant", content="旧回答"),
        ]
    )
    factory = ContextManager(llm=FakeLLM(), config=AgentConfig(), token_estimator=estimator)
    context = factory.for_run(original, "  3 ", ["fake_logs"])
    original.messages[0].content = "修改原对象"
    defs = [describe_tool(FakeTool({}))]
    first = context.build(defs)
    assert [m.content for m in first.messages[1:]] == ["旧问题", "旧回答", "  3 "]
    assert "read_evidence" not in first.messages[0].content
    assert estimator.estimate.call_count == 5
    first.tools[0]["parameters"].clear()
    first.messages[1].content = "修改快照"
    second = context.build(defs)
    assert second.messages[1].content == "旧问题" and second.tools == defs
    assert estimator.estimate.call_count == 5
    defs[0]["parameters"]["required"] = []
    context.build(defs)
    assert estimator.estimate.call_count == 6
    context.append_assistant(Message(role="assistant", content="新回答"))
    assert context.build(defs).messages[-1].content == "新回答"
    assert estimator.estimate.call_count == 7
    exported = context.to_session()
    assert len(exported.messages) == 4 and exported.created_at == original.created_at
    exported.messages.clear()
    assert len(context.to_session().messages) == 4 and len(original.messages) == 2
    fresh = factory.for_run(Session(), "新问题", [])
    assert len(fresh.build([]).messages) == 2 and estimator.estimate.call_count == 9


def test_export_preserves_conflict_detection() -> None:
    """同一版本派生的执行不能覆盖其他已提交的消息。"""
    store = SessionManager()
    factory = ContextManager(llm=FakeLLM(), config=AgentConfig())
    for question in ("第一问", "第二问"):
        context = factory.for_run(store.get_or_create(), question, [])
        context.append_assistant(Message(role="assistant", content="回答"))
        session = context.to_session()
        stale = context.to_session()
        store.save(session)
        with pytest.raises(SessionError):
            store.save(stale)
    assert len(store.get_or_create().messages) == 4


@pytest.mark.parametrize("reader", [True, False])
def test_batch_atomicity_and_compression_once(
    reader: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    """错序结果不能部分写入，只有支持回读时才压缩，反复构建不再处理旧工具。"""
    factory = ContextManager(
        llm=FakeLLM(), config=AgentConfig(tool_result_compression_threshold_tokens=1)
    )
    names = ["list_metrics"] + (["read_evidence"] if reader else [])
    context = factory.for_run(Session(), "指标", names)
    calls = [ToolCall(name="list_metrics", tool_call_id=i) for i in ("a", "b")]
    assistant = Message(role="assistant", tool_calls=calls)
    data = {
        "source": "prometheus",
        "metrics": [f"service_latency_{i}" for i in range(50)],
        "count": 50,
        "truncated": True,
    }
    eid = context.evidence_store.save(
        tool_name="list_metrics", tool_call_id="a", round_number=1, result=data
    )
    results = [
        ToolResult(tool_call_id="a", status="success", result=data, evidence_id=eid),
        ToolResult(tool_call_id="b", status="error", error_code="tool_timeout", error="超时"),
    ]
    for invalid in (results[:1], results[::-1]):
        with pytest.raises(ValueError, match="不匹配"):
            context.append_tool_batch(assistant, invalid, None)
    assert len(context.build([]).messages) == 2
    context.append_tool_batch(assistant, results, None)
    monkeypatch.setattr(ToolResultCompressor, "compress", Mock(side_effect=AssertionError))
    current = context.build([])
    assert current == context.build([]) and current.messages[-1].tool_result == results[1]
    session = context.to_session()
    assert (
        len(session.messages) == 4
        and session.messages[-2].tool_result.result.get("compressed", False) == reader
    )
    assert session.evidence[0].result == results[0].result == data
    assert session.messages == current.messages[1:]
