"""离线核对逐轮输入的组成、工具归属以及估算值与服务端用量的边界。"""

import json
import math
from collections.abc import Sequence

import pytest

from microsre.agent.loop import AgentLoop
from microsre.agent.messages import Message, ToolCall
from microsre.agent.prompts import build_system_prompt
from microsre.agent.stats import ExecutionStats, TokenUsage
from microsre.config import AgentConfig
from microsre.context.budget import ContextBudget
from microsre.context.manager import ContextManager
from microsre.context.tokens import HeuristicTokenEstimator
from microsre.llm.exceptions import LLMTimeoutError
from microsre.tools.builtin.read_evidence import ReadEvidence
from microsre.tools.registry import ToolRegistry
from tests.fakes import FakeClock, FakeLLM, FakeTool


class RecordingEstimator:
    """用字符数作可核对的权重，仅在测试中保留传给估算器的片段。"""

    def __init__(self) -> None:
        """初始化当前测试的片段列表。"""
        self.parts: list[str] = []

    def estimate(self, text: str) -> int:
        """记录收到的原文，便于独立核对协议字段。"""
        self.parts.append(text)
        return len(text)


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("", 0),
        ("支付失败。", 5),
        ("order failed", 5),
        ("0123456", 3),
        ("支付API 503!", 6),
        ('{"code":1234}', 8),
        ("    \t\n", 3),
        ("a_b/😀", 5),
    ],
)
def test_offline_estimator(text: str, expected: int) -> None:
    """中英数字、JSON、标点和空白分段计数，同一文本的估算可复现。"""
    estimator = HeuristicTokenEstimator()
    assert estimator.estimate(text) == estimator.estimate(text) == expected


def test_plain_question_and_independent_runs() -> None:
    """未指定工具时估算用户输入和会话读取工具，多次调查各自维护峰值与用量。"""
    estimator = RecordingEstimator()
    empty = ExecutionStats()
    assert empty.peak_context is None and empty.peak_reported_input_tokens is None
    assert empty.cumulative_estimated_input_tokens == 0

    def answer(messages: Sequence[Message]) -> Message:
        """首次调用模型时已经估算本轮输入。"""
        definitions, system, user = map(json.loads, estimator.parts)
        assert system == {"role": "system", "content": build_system_prompt(10)}
        assert [t["function"]["name"] for t in definitions] == ["read_evidence"]
        assert user == {"role": "user", "content": messages[1].content}
        return Message(role="assistant", content="回答")

    zero = TokenUsage(prompt_tokens=0, completion_tokens=0, total_tokens=0)
    model = FakeLLM(answer, Message(role="assistant", content="第二次", usage=zero))
    agent = AgentLoop(
        model,
        registry=ToolRegistry([ReadEvidence()]),
        context_manager=ContextManager(token_estimator=estimator),
        config=AgentConfig(),
    )
    first = agent.run("你好").stats
    agent.clear_session()
    second = agent.run("新的问题").stats

    (row,) = first.context_rounds
    assert row is first.peak_context
    assert row.round_number == row.model_request_count == 1 and row.message_count == 2
    assert row.tool_count == 1
    assert row.retry_count == row.assistant_tokens == 0
    assert row.tool_result_tokens == row.tool_result_ratio == 0
    assert row.tool_definition_tokens == len(estimator.parts[0])
    assert row.system_tokens == len(estimator.parts[1])
    assert row.user_tokens == len(estimator.parts[2])
    assert (
        row.estimated_input_tokens
        == row.system_tokens + row.user_tokens + row.tool_definition_tokens
    )
    assert row.budget.input_budget_tokens == 131_072 and first.peak_budget_round is row
    assert first.warning_rounds == first.exceeded_rounds == 0
    assert first.peak_reported_input_tokens is None and row.usage == TokenUsage()
    assert not first.usage_complete and second.usage_complete
    (again,) = second.context_rounds
    assert again is not row and again.round_number == 1
    assert second.peak_reported_input_tokens == 0 and again.usage == zero
    assert second.cumulative_estimated_input_tokens == sum(map(len, estimator.parts[3:]))


def test_rounds_map_reused_ids_to_their_own_tools() -> None:
    """同轮多工具、失败结果与跨轮复用 ID 按各自所在批次归属，不倒改早期快照。"""
    logs = FakeTool({"order": '支付\n"异常"'}, name="logs")
    events = FakeTool({"order": ValueError("内部信息"), "payment": "ok"}, name="events")
    first_call = ToolCall(tool_call_id="same", name="logs", arguments={"service": "order"})
    failed = ToolCall(tool_call_id="other", name="events", arguments={"service": "order"})
    next_call = ToolCall(tool_call_id="same", name="events", arguments={"service": "payment"})
    usage = TokenUsage(prompt_tokens=99, completion_tokens=7, total_tokens=106)
    reply = Message(role="assistant", tool_calls=[first_call, failed], content="检查", usage=usage)
    model = FakeLLM(
        reply,
        Message(role="assistant", tool_calls=[next_call], usage=TokenUsage(completion_tokens=0)),
        Message(role="assistant", content="结论", usage=TokenUsage(prompt_tokens=12)),
    )
    estimator = RecordingEstimator()
    result = AgentLoop(
        model,
        registry=ToolRegistry([logs, events, ReadEvidence()]),
        context_manager=ContextManager(token_estimator=estimator),
        config=AgentConfig(),
    ).run("排查")
    stats = result.stats
    first, second, third = stats.context_rounds
    assert [r.round_number for r in stats.context_rounds] == [1, 2, 3]
    assert [r.message_count for r in stats.context_rounds] == [2, 5, 7]
    assert all(r.tool_count == 3 for r in stats.context_rounds)
    definitions, system, user, batch, log, error, followup, event = estimator.parts
    assert json.loads(definitions) == [{"type": "function", "function": t} for t in model.tools[0]]
    assert first.tool_definition_tokens == third.tool_definition_tokens == len(definitions)
    assert first.system_tokens == len(system) and first.user_tokens == len(user)
    assert first.estimated_input_tokens == len(definitions + system + user)
    assert first.tool_result_tokens_by_name == {}
    assert second.assistant_tokens == len(batch)
    assert second.tool_result_tokens_by_name == {"logs": len(log), "events": len(error)}
    assert third.tool_result_tokens_by_name == {"logs": len(log), "events": len(error + event)}
    assert third.assistant_tokens == len(batch + followup)
    assert third.tool_result_tokens == len(log + error + event)
    assert third.estimated_input_tokens == sum(map(len, estimator.parts))
    assert third.tool_result_ratio == third.tool_result_tokens / third.estimated_input_tokens
    assert stats.peak_context is third and stats.peak_reported_input_tokens == 99
    assert stats.cumulative_estimated_input_tokens == sum(
        row.estimated_input_tokens for row in stats.context_rounds
    )

    assert first.usage == usage and second.usage == TokenUsage(completion_tokens=0)
    assert third.usage == TokenUsage(prompt_tokens=12)
    assert stats.usage == TokenUsage(prompt_tokens=111, completion_tokens=7, total_tokens=106)
    assert not stats.usage_complete
    assert json.loads(json.loads(error)["content"])["error_code"] == "execution_error"
    assert "内部信息" not in error and "usage" not in batch and "limit" not in batch
    assert logs.calls == [{"service": "order", "limit": 10}]
    assert first_call.arguments == {"service": "order"} and model.histories[1][2] == reply
    assert result.messages[:-1] == model.histories[-1]
    assert "支付" not in stats.model_dump_json()


def test_unregistered_names_are_not_persisted_in_stats() -> None:
    """未知工具的结果仍占上下文，统计中不保留模型提供的任意名称或调用标识。"""
    model = FakeLLM(
        Message(
            role="assistant",
            tool_calls=[
                ToolCall(tool_call_id="private-1", name="private-name"),
                ToolCall(tool_call_id="private-2", name="private-other"),
            ],
        ),
        Message(role="assistant", content="结束"),
    )
    stats = (
        AgentLoop(
            model, registry=ToolRegistry(), config=AgentConfig(), context_manager=ContextManager()
        )
        .run("private-question")
        .stats
    )
    row = stats.context_rounds[1]
    assert row.tool_result_tokens > 0
    assert row.tool_result_tokens_by_name == {"未知工具": row.tool_result_tokens}
    assert "private" not in stats.model_dump_json()


@pytest.mark.parametrize("invalid", [True, -1, None])
def test_estimator_failure_never_retries_model(
    invalid: int | None, caplog: pytest.LogCaptureFixture
) -> None:
    """估算失败只降级受影响的片段，不打断正常问答或记录异常原文。"""

    class BrokenEstimator:
        """模拟拒绝输入或返回非法数值的分词器。"""

        def estimate(self, text: str) -> int:
            """故意将输入带入异常，检查它不会进入日志。"""
            if invalid is None:
                raise ValueError(text)
            return invalid

    model = FakeLLM(Message(role="assistant", content="已完成"))
    result = AgentLoop(
        model,
        registry=ToolRegistry([ReadEvidence()]),
        context_manager=ContextManager(token_estimator=BrokenEstimator()),
        config=AgentConfig(),
    ).run("private-question")
    assert result.final_answer == "已完成" and result.stats.model_request_count == 1
    assert result.stats.retry_count == 0 and len(model.histories) == 1
    text = '{"role":"user","content":"private-question"}'
    assert result.stats.peak_context.user_tokens == HeuristicTokenEstimator().estimate(text)
    assert "默认估算" in caplog.text and "private" not in caplog.text


def test_protocol_estimate_does_not_reject_a_custom_client_history() -> None:
    """自定义模型仍能看到参数错误，统计不能提前抛出适配层的编码异常。"""
    call = ToolCall(tool_call_id="x", name="fake_logs", arguments={"service": math.nan})
    estimator = RecordingEstimator()
    model = FakeLLM(
        Message(role="assistant", tool_calls=[call], usage=TokenUsage(prompt_tokens=123)),
        Message(role="assistant", content="参数有误"),
    )
    result = AgentLoop(
        model,
        registry=ToolRegistry([FakeTool({}), ReadEvidence()]),
        context_manager=ContextManager(token_estimator=estimator),
        config=AgentConfig(),
    ).run("检查")
    assert result.stop_reason == "final_answer" and result.stats.tool_execution_count == 0
    assert model.histories[1][-1].tool_result.error_code == "invalid_arguments"
    assert math.isnan(model.histories[1][-2].tool_calls[0].arguments["service"])
    assert result.stats.context_rounds[1].tool_result_tokens > 0
    assert "usage" not in estimator.parts[-2]


def test_retry_and_last_unsent_batch() -> None:
    """重试沿用同一份估算，轮数耗尽时最后的助手请求与工具结果仍回填但不计入。"""
    estimator = RecordingEstimator()
    clock = FakeClock()
    tool = FakeTool({"order": "第一批", "payment": "未发送结果"})
    model = FakeLLM(
        Message(
            role="assistant",
            tool_calls=[ToolCall(tool_call_id="a", name=tool.name, arguments={"service": "order"})],
        ),
        LLMTimeoutError(),
        Message(
            role="assistant",
            tool_calls=[
                ToolCall(tool_call_id="b", name=tool.name, arguments={"service": "payment"})
            ],
            usage=TokenUsage(prompt_tokens=0),
        ),
    )
    budget = ContextBudget(context_window=5000, reserved_output_tokens=100)
    result = AgentLoop(
        model.with_retry_options(sleep=clock.sleep),
        registry=ToolRegistry([tool, ReadEvidence()]),
        context_manager=ContextManager(token_estimator=estimator),
        config=AgentConfig(max_steps=2, context_budget=budget),
    ).run("调查")
    assert result.stop_reason == "max_steps" and clock.waits == [1]
    assert model.histories[1] == model.histories[2] == result.messages[:-2]
    assert result.messages[-1].tool_result.result == "未发送结果"
    assert result.stats.tool_execution_count == len(tool.calls) == 2
    first, last = result.stats.context_rounds
    assert (first.model_request_count, first.retry_count) == (1, 0)
    assert (last.model_request_count, last.retry_count) == (2, 1)
    assert last.message_count == 4 and last.usage.prompt_tokens == 0
    assert result.stats.peak_reported_input_tokens == 0
    assert len(estimator.parts) == 5
    assert "第一批" in estimator.parts[-1] and "未发送结果" not in str(estimator.parts)
    assert last.estimated_input_tokens == sum(map(len, estimator.parts))
    assert last.budget == budget.evaluate(sum(map(len, estimator.parts)))
    assert last.budget.remaining_tokens == budget.input_budget_tokens - last.estimated_input_tokens
    assert result.stats.peak_budget_round is last
    assert result.stats.cumulative_estimated_input_tokens == (
        first.estimated_input_tokens + last.estimated_input_tokens
    )
