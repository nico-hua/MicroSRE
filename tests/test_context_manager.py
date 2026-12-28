"""核对无状态上下文构建、独立缓存与单次会话提交。"""

from unittest.mock import Mock, patch

import pytest

from microsre.agent.messages import Message, ToolCall
from microsre.agent.runner import AgentRunner
from microsre.config import AgentConfig
from microsre.context.budget import ContextBudget
from microsre.context.compactor import HistoryCompactor, InvestigationSummary
from microsre.context.manager import ContextManager, EstimateCache
from microsre.session.manager import SessionError, SessionManager
from microsre.session.session import Session
from microsre.tools.base import describe_tool
from microsre.tools.registry import ToolRegistry
from tests.fakes import FakeLLM, FakeTool, make_agent


def test_history_and_input_isolation_and_estimate_cache() -> None:
    """只估算新增后缀及变化的工具定义，快照修改不影响输入、缓存或其他会话。"""
    estimator = Mock()
    estimator.estimate.return_value = 1
    config = AgentConfig()
    context = ContextManager(
        config=config,
        token_estimator=estimator,
        compactor=HistoryCompactor(llm=FakeLLM(), config=config, token_estimator=estimator),
    )
    original = Session(
        messages=[
            Message(role="user", content="旧问题"),
            Message(role="assistant", content="旧回答"),
        ]
    )
    definitions = [describe_tool(FakeTool({}))]
    new = [Message(role="user", content="  3 ")]
    args = dict(
        history=original.messages,
        new_messages=new,
        tools=definitions,
        max_steps=2,
        summary=None,
        summary_until=0,
        evidence_ids=set(),
        cache=EstimateCache(),
    )
    first = context.build(**args)
    assert [m.content for m in first.messages[1:]] == ["旧问题", "旧回答", "  3 "]
    assert "read_evidence" not in first.messages[0].content
    assert estimator.estimate.call_count == 5
    first.tools[0]["parameters"].clear()
    first.messages[1].content = "修改快照"
    second = context.build(**args)
    assert second.messages[1].content == "旧问题" and second.tools == definitions
    assert estimator.estimate.call_count == 5
    definitions[0]["parameters"]["required"] = []
    context.build(**args)
    assert estimator.estimate.call_count == 6
    new.append(Message(role="assistant", content="新回答"))
    assert context.build(**args).messages[-1].content == "新回答"
    assert estimator.estimate.call_count == 7
    assert len(original.messages) == 2
    fresh = context.build(
        history=[],
        new_messages=[Message(role="user", content="新问题")],
        tools=[],
        max_steps=3,
        summary=None,
        summary_until=0,
        evidence_ids=set(),
    )
    assert len(fresh.messages) == 2 and estimator.estimate.call_count == 9
    original.messages[0].content = "修改原对象"
    changed = context.build(**args)
    assert changed.messages[1].content == "修改原对象" and second.messages[1].content == "旧问题"
    assert estimator.estimate.call_count == 14


def test_exact_budget_then_compact_and_reuse_across_decisions() -> None:
    """恰好达到预算不请求摘要。压缩结果覆盖当前执行中的工具批次，另一请求不继承摘要。"""
    estimator = Mock()
    estimator.estimate.side_effect = lambda text: (
        30 if "大消息" in text and '"role":"tool"' in text else 1
    )
    summary = InvestigationSummary(
        findings=[], hypotheses=[], counter_evidence=[], pending_checks=["复核"]
    )
    llm = FakeLLM(Message(role="assistant", content=summary.model_dump_json()))
    config = AgentConfig(context_budget=ContextBudget(context_window=33))
    context = ContextManager(
        config=config,
        token_estimator=estimator,
        compactor=HistoryCompactor(config=config, llm=llm, token_estimator=estimator),
    )
    current = [
        Message(role="user", content="查"),
        Message(role="assistant", tool_calls=[ToolCall(name="fake_logs", tool_call_id="q")]),
        Message(
            role="tool", tool_result={"tool_call_id": "q", "status": "success", "result": "大消息"}
        ),
    ]
    args = dict(
        history=[],
        new_messages=current,
        tools=[],
        max_steps=5,
        summary=None,
        summary_until=0,
        evidence_ids=set(),
        cache=EstimateCache(),
    )
    assert context.build(**args).summary is None and not llm.histories
    current.extend(
        [
            Message(role="assistant", tool_calls=[ToolCall(name="fake_logs", tool_call_id="q")]),
            Message(
                role="tool",
                tool_result={"tool_call_id": "q", "status": "success", "result": "小消息"},
            ),
        ]
    )
    updated = context.build(**args)
    assert updated.summary == summary and updated.summary_until == 3
    assert updated.messages[1:] == [summary.as_message(), current[0], *current[-2:]]
    args.update(summary=updated.summary, summary_until=updated.summary_until)
    assert context.build(**args) == updated
    fresh = context.build(
        history=[],
        new_messages=current[:1],
        tools=[],
        max_steps=2,
        summary=None,
        summary_until=0,
        evidence_ids=set(),
    )
    assert fresh.summary is None and fresh.summary_until == 0
    assert fresh.messages[1:] == current[:1] and llm.tools == [[]]


def test_session_revision_and_created_at_survive_multiple_executions() -> None:
    """实际提交保留创建时间和版本，旧会话快照不能覆盖新消息。"""
    manager = SessionManager()
    first = Session(
        messages=[Message(role="user", content="旧问"), Message(role="assistant", content="旧答")]
    )
    manager.save(first)
    llm = FakeLLM(Message(role="assistant", content="一"), Message(role="assistant", content="二"))
    loop = make_agent(llm, registry=ToolRegistry([]), session_manager=manager)
    with patch.object(AgentRunner, "run", autospec=True, side_effect=AgentRunner.run) as run:
        for question in ("第一问", "第二问"):
            stale = manager.get_or_create()
            loop.run(question)
            assert manager.get_or_create().created_at == first.created_at
            with pytest.raises(SessionError, match="其他命令"):
                manager.save(stale)
    assert run.call_count == 2 and run.call_args_list[0].args[0] is run.call_args_list[1].args[0]
    assert [m.content for m in manager.get_or_create().messages] == [
        "旧问",
        "旧答",
        "第一问",
        "一",
        "第二问",
        "二",
    ]
