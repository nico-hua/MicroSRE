"""核对执行编排、重试边界和终止工具回执。"""

from unittest.mock import patch

import pytest

from microsre.agent.messages import Message, ToolCall
from microsre.agent.runner import AgentRunner
from microsre.config import AgentConfig
from microsre.context.manager import ContextManager
from microsre.llm.exceptions import LLMTimeoutError
from microsre.session.session import Session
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
    context = ContextManager(config=AgentConfig(max_steps=steps), llm=model).for_run(
        Session(), "用户", registry.list_names()
    )
    runner = AgentRunner(
        llm=model, registry=registry.for_run(evidence_store=context.evidence_store), max_steps=steps
    )
    result = runner.run(context)
    session = context.to_session()
    assert len(session.messages) == 1 + steps * 2 and not session.evidence
    assert session.messages[2].tool_result.status == "error"
    if steps == 1:
        assert result.stop_reason == "max_steps"
    else:
        assert result.stop_reason == "reply_to_user" and result.final_answer == "好"
        assert session.messages[-2].tool_calls[0].arguments == {"message": "好"}
        assert session.messages[-1].tool_result.result == "已成功回复用户"
