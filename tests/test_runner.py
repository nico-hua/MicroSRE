"""分别核对调查的初始化、逻辑步骤、实际请求与末轮回填。"""

from unittest.mock import Mock

import pytest

from microsre.agent.loop import AgentLoop
from microsre.agent.messages import AgentResult, Message, ToolCall
from microsre.agent.prompts import build_system_prompt
from microsre.agent.runner import AgentRunner, AgentRunSpec
from microsre.agent.stats import ExecutionStats, TokenUsage
from microsre.config import AgentConfig
from microsre.context.manager import ContextManager
from microsre.llm.exceptions import LLMTimeoutError
from microsre.tools.registry import ToolRegistry
from tests.fakes import FakeClock, FakeLLM, FakeTool


def _request(*ids: str, usage: TokenUsage | None = None) -> Message:
    """同批使用不同标识请求相同工具，便于核对判重与回填。"""
    return Message(
        role="assistant",
        tool_calls=[
            ToolCall(tool_call_id=key, name="fake_logs", arguments={"service": "order"})
            for key in ids
        ],
        usage=usage,
    )


def test_loop_delegates_once_per_question_before_estimating_input(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """一次提问即使需要多步也只进入一次执行器，再次提问时重新组装依赖。"""
    clock = FakeClock()
    monkeypatch.setattr("microsre.agent.loop.monotonic", clock)
    estimator = Mock()
    estimator.estimate.return_value = 10
    runs: list[AgentRunSpec] = []

    class RecordingRunner(AgentRunner):
        """在执行首轮之前记录调查边界，随后交给真实执行器推进。"""

        def run(self, spec: AgentRunSpec) -> AgentResult:
            """初始消息已就绪，模型输入还未构建。"""
            estimator.estimate.assert_not_called()
            assert spec.stats.context_rounds == []
            assert spec.messages == [
                Message(role="system", content=build_system_prompt(spec.max_steps)),
                Message(role="user", content=f"调查 {len(runs) + 1}"),
            ]
            runs.append(spec)
            clock.now += 2
            return super().run(spec)

    answer = Message(role="assistant", content="完成")
    model = FakeLLM(_request("a"), answer, answer)
    loop = AgentLoop(
        model,
        registry=ToolRegistry([FakeTool({"order": "正常"})]),
        context_manager=ContextManager(token_estimator=estimator),
        runner=RecordingRunner(),
        config=AgentConfig(),
    )
    first = loop.run("调查 1")
    assert len(runs) == 1 and first.model_call_count == 2
    estimator.reset_mock()
    loop.clear_session()
    second = loop.run("调查 2")
    assert len(runs) == 2 and second.model_call_count == 1
    assert first.stats.elapsed_seconds == second.stats.elapsed_seconds == 2
    assert runs[0].stats is not runs[1].stats
    assert runs[0].registry is not runs[1].registry
    assert runs[0].context_manager is not runs[1].context_manager
    assert [row.round_number for row in second.stats.context_rounds] == [1]


def test_runner_records_two_decisions_with_four_requests_and_one_tool_execution() -> None:
    """两轮分别重试一次，各自只构建一次上下文，失败请求的用量保持未知。"""
    clock = FakeClock()
    usage = TokenUsage(prompt_tokens=3, completion_tokens=0, total_tokens=3)
    model = FakeLLM(
        LLMTimeoutError(),
        _request("a", usage=usage),
        LLMTimeoutError(),
        Message(role="assistant", content="完成", usage=usage),
        max_retries=1,
        sleep=clock.sleep,
    )
    tool = FakeTool({"order": "已返回日志"})
    stats = ExecutionStats()
    manager = ContextManager()
    spec = AgentRunSpec(
        messages=manager.build_initial_messages("调查", max_steps=2),
        llm=model,
        registry=ToolRegistry([tool]).for_run(stats),
        context_manager=manager,
        max_steps=2,
        stats=stats,
    )
    result = AgentRunner().run(spec)

    assert result.stop_reason == "final_answer" and result.final_answer == "完成"
    assert (stats.model_call_count, stats.model_request_count, stats.retry_count) == (2, 4, 2)
    assert clock.waits == [1, 1]
    assert stats.tool_call_count == stats.tool_execution_count == len(tool.calls) == 1
    assert stats.usage == TokenUsage(prompt_tokens=6, completion_tokens=0, total_tokens=6)
    assert not stats.usage_complete
    assert [(r.round_number, r.message_count) for r in stats.context_rounds] == [(1, 2), (2, 4)]
    assert all((r.model_request_count, r.retry_count) == (2, 1) for r in stats.context_rounds)
    assert (
        model.histories[0]
        == model.histories[1]
        == [
            Message(role="system", content=build_system_prompt(2)),
            Message(role="user", content="调查"),
        ]
    )
    assert model.histories[2] == model.histories[3] == result.messages[:-1]
    assert model.histories[2][-1].tool_result.result == "已返回日志"


def test_exhausted_requests_leave_one_round_without_an_assistant_message() -> None:
    """耗尽重试后向上抛出最后的异常，保留实际尝试次数和未知用量。"""
    clock = FakeClock()
    last = LLMTimeoutError()
    model = FakeLLM(LLMTimeoutError(), last, max_retries=1, sleep=clock.sleep)
    stats = ExecutionStats()
    manager = ContextManager()
    spec = AgentRunSpec(
        messages=manager.build_initial_messages("调查", max_steps=2),
        llm=model,
        registry=ToolRegistry().for_run(stats),
        context_manager=manager,
        max_steps=2,
        stats=stats,
    )
    with pytest.raises(LLMTimeoutError) as error:
        AgentRunner().run(spec)

    assert error.value is last
    assert spec.messages == [
        Message(role="system", content=build_system_prompt(2)),
        Message(role="user", content="调查"),
    ]
    assert (stats.model_call_count, stats.model_request_count, stats.retry_count) == (1, 2, 1)
    (row,) = stats.context_rounds
    assert (row.model_request_count, row.retry_count) == (2, 1)
    assert row.usage == stats.usage == TokenUsage() and not stats.usage_complete


def test_runner_uses_step_number_for_evidence_and_finishes_last_batch() -> None:
    """即使统计已有计数，证据轮次也从 1 起算，最后一批全部回填且不再发给模型。"""
    # 让统计与实际步骤刻意错开，避免执行器误用累计计数控制循环或标记证据。
    stats = ExecutionStats(model_call_count=9)
    tool = FakeTool({"order": "日志"})
    tool.provides_evidence = True
    registry = ToolRegistry([tool]).for_run(stats)
    manager = ContextManager(evidence_store=registry.evidence_store)
    model = FakeLLM(_request("a"), _request("a", "b", "c"))
    spec = AgentRunSpec(
        messages=manager.build_initial_messages("查单", max_steps=2),
        llm=model,
        registry=registry,
        context_manager=manager,
        max_steps=2,
        stats=stats,
    )
    result = AgentRunner().run(spec)

    assert result.stop_reason == "max_steps" and result.final_answer is None
    assert len(model.histories) == 2 and model.histories[-1] == result.messages[:4]
    assert [row.message_count for row in stats.context_rounds] == [2, 4]
    batch = [message.tool_result for message in result.messages[-3:]]
    assert [item.tool_call_id for item in batch] == ["a", "b", "c"]
    assert [item.evidence_id for item in batch] == ["E002", "E003", None]
    assert batch[-1].error_code == "duplicate_call"
    assert [entry["round_number"] for entry in registry.evidence_store.index()] == [1, 2, 2]
    assert stats.tool_call_count == 4 and stats.tool_execution_count == len(tool.calls) == 3
