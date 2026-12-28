"""核对执行编排、重试边界和终止工具回执。"""

from unittest.mock import patch

import pytest

from microsre.agent.messages import Message, ToolCall, ToolResult
from microsre.agent.runner import AgentRunner, AgentRunResult, AgentRunSpec
from microsre.config import AgentConfig
from microsre.context.compactor import HistoryCompactor, InvestigationSummary
from microsre.context.manager import ContextManager
from microsre.context.tokens import HeuristicTokenEstimator
from microsre.llm.exceptions import LLMTimeoutError
from microsre.session.session import Session
from microsre.tools.builtin.read_evidence import ReadEvidence
from microsre.tools.registry import ToolRegistry
from tests.fakes import FakeClock, FakeLLM, FakeTool, make_agent, saved_messages


def test_one_runner_per_input_including_retries() -> None:
    """一次输入、两次决策、四次请求只执行一次工具。"""
    clock = FakeClock()
    tool = FakeTool({"payment": "slow"})
    query = ToolCall(tool_call_id="a", name=tool.name, arguments={"service": "payment"})
    llm = FakeLLM(
        LLMTimeoutError(),
        Message(role="assistant", tool_calls=[query]),
        LLMTimeoutError(),
        Message(role="assistant", content="查询完成"),
        sleep=clock.sleep,
        max_retries=1,
    )
    loop = make_agent(
        llm, registry=ToolRegistry([tool]), config=AgentConfig(max_steps=2, max_retries=0)
    )
    with patch.object(AgentRunner, "run", autospec=True, side_effect=AgentRunner.run) as run:
        result = loop.run("确认")
    run.assert_called_once()
    spec = run.call_args.args[1]
    assert spec.session.messages == [] and spec.session.evidence == []
    assert spec.user_message == Message(role="user", content="确认")
    assert spec.max_steps == 2
    assert result.model_dump(exclude_none=True) == {
        "stop_reason": "final_answer",
        "final_answer": "查询完成",
    }
    assert len(tool.calls) == 1 and clock.waits == [1, 1]
    first, retry, follow, again = llm.histories
    assert first == retry and follow == again and again[1:] == saved_messages()[:-1]


@pytest.mark.parametrize("steps", [1, 2])
def test_runner_only_mutates_request_context(steps: int) -> None:
    """末轮失败写入错误，有剩余轮数时允许改正。"""
    bad = ToolCall(tool_call_id="x", name="reply_to_user", arguments={"message": " "})
    ok = ToolCall(tool_call_id="y", name="reply_to_user", arguments={"message": " 好 "})
    model = FakeLLM(
        Message(role="assistant", tool_calls=[bad]), Message(role="assistant", tool_calls=[ok])
    )
    registry = ToolRegistry()
    runner = _runner(model, registry)
    session = Session()
    completed = runner.run(AgentRunSpec(session, Message(role="user", content="用户"), steps))
    assert not session.messages and not session.evidence
    result = completed.result
    assert len(completed.new_messages) == 1 + steps * 2 and not completed.evidence
    assert completed.new_messages[2].tool_result.status == "error"
    if steps == 1:
        assert result.stop_reason == "max_steps"
    else:
        assert result.stop_reason == "reply_to_user" and result.final_answer == "好"
        assert completed.new_messages[-2].tool_calls[0].arguments == {"message": "好"}
        assert completed.new_messages[-1].tool_result.result == "已成功回复用户"


def _runner(model: FakeLLM, registry: ToolRegistry) -> AgentRunner:
    """直接构建可复用的执行器，不涉及会话文件。"""
    config = AgentConfig()
    estimator = HeuristicTokenEstimator()
    context = ContextManager(
        config=config,
        token_estimator=estimator,
        compactor=HistoryCompactor(llm=model, config=config, token_estimator=estimator),
    )
    return AgentRunner(llm=model, registry=registry, context_manager=context)


@pytest.mark.parametrize("steps", [0, -1, True, False, 1.5, "1"])
def test_spec_rejects_invalid_steps(steps: object) -> None:
    """限额必须是严格的正整数。"""
    with pytest.raises(ValueError, match="max_steps"):
        AgentRunSpec(Session(), Message(role="user", content="问"), steps)


def test_spec_rejects_non_user() -> None:
    """调用方不能注入额外的系统消息。"""
    with pytest.raises(ValueError, match="user_message"):
        AgentRunSpec(Session(), Message(role="system", content="系统"), 3)


def test_completed_run_preserves_snapshot_and_only_exports_delta() -> None:
    """旧摘要与证据可继续使用，但不能进入增量历史或被执行结果反向修改。"""
    query = ToolCall(name="lookup", tool_call_id="x", arguments={"service": "order"})
    tool = FakeTool({"order": "旧结论"}, name="lookup")
    tool.provides_evidence = True
    read = ToolCall(name="read_evidence", tool_call_id="x", arguments={"evidence_id": "E001"})
    model = FakeLLM(
        Message(role="assistant", tool_calls=[query]),
        Message(role="assistant", tool_calls=[read]),
        Message(role="assistant", content="答"),
    )
    runner = _runner(model, ToolRegistry([tool, ReadEvidence()]))
    user = Message(role="user", content="查")
    first = runner.run(AgentRunSpec(Session(), user, 1))
    summary = InvestigationSummary(
        findings=[{"text": "已查", "evidence_ids": ["E001"]}],
        hypotheses=[],
        counter_evidence=[],
        pending_checks=[],
    )
    session = Session(
        messages=list(first.new_messages),
        summary=summary,
        summary_until=3,
        evidence=list(first.evidence),
    )
    before = session.model_copy(deep=True)
    question = Message(role="user", content="  3 ")
    completed = runner.run(AgentRunSpec(session, question, 2))
    assert isinstance(completed, AgentRunResult) and completed.result.final_answer == "答"
    assert completed.new_messages[0] == question
    assert [m.role for m in completed.new_messages] == ["user", "assistant", "tool", "assistant"]
    assert model.histories[1][1:] == [summary.as_message(), question]
    assert completed.new_messages[2].tool_result.result["data"] == ["旧结论"]
    assert completed.summary == summary and completed.summary_until == 3
    assert completed.evidence == first.evidence and completed.evidence[0] is not session.evidence[0]
    assert len(tool.calls) == 1
    completed.summary.findings.clear()
    completed.new_messages[0].content = "变更"
    assert session == before and question.content == "  3 "


@pytest.mark.parametrize("ids", [[], ["b", "a"], ["a"], ["a", "a"], ["a", "b", "c"]])
def test_runner_rejects_broken_batches(ids: list[str]) -> None:
    """即使注册器返回错配的工具结果也不能将半个批次交给模型。"""
    assistant = Message(
        role="assistant",
        tool_calls=[ToolCall(name="fake_logs", tool_call_id=i) for i in ("a", "b")],
    )
    llm = FakeLLM(assistant)
    registry = ToolRegistry([])
    replies = [ToolResult(tool_call_id=i, status="success") for i in ids]
    session = Session()
    with (
        patch.object(registry, "execute_for_step", return_value=replies),
        pytest.raises(ValueError, match="不匹配"),
    ):
        _runner(llm, registry).run(AgentRunSpec(session, Message(role="user", content="问"), 2))
    assert len(llm.histories) == 1 and not session.messages
