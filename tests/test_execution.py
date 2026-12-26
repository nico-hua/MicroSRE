"""离线检验执行上限、统计口径和调用配对。"""

from collections.abc import Sequence
from typing import Any

import pytest
from pydantic import ValidationError, field_validator

from microsre.agent.budget import ExecutionLimits
from microsre.agent.loop import AgentLoop
from microsre.agent.messages import Message, ToolCall
from microsre.agent.stats import TokenUsage
from microsre.llm.exceptions import (
    LLMAuthenticationError,
    LLMConfigurationError,
    LLMConnectionError,
    LLMInvalidResponseError,
    LLMRateLimitError,
    LLMServiceError,
    LLMTimeoutError,
    LLMUnsupportedToolError,
)
from microsre.tools.demo import create_demo_tools
from tests.fakes import FakeClock, FakeLLM, FakeTool, LogQuery


def request(*services: str, usage: TokenUsage | None = None) -> Message:
    """按参数顺序请求多次日志，调用标识仅在当轮唯一。"""
    return Message(
        role="assistant",
        tool_calls=[
            ToolCall(tool_call_id=f"log-{i}", name="query_logs", arguments={"service": service})
            for i, service in enumerate(services)
        ],
        usage=usage,
    )


def test_three_requests_with_budget_for_two() -> None:
    """三次请求只执行前两次，整轮逐条回填，不能开启下一轮。"""
    model = FakeLLM(request("order", "payment", "gateway"))
    tool = FakeTool({"order": "A", "payment": "B", "gateway": "C"})
    result = AgentLoop(model, [tool], limits=ExecutionLimits(max_tool_calls=2)).run("调查")
    assert result.stop_reason == "max_tool_calls" and result.final_answer is None
    assert len(model.histories) == result.model_call_count == result.stats.model_request_count == 1
    assert result.tool_call_count == result.stats.tool_call_count == 3
    assert result.stats.tool_execution_count == 2
    assert [call["service"] for call in tool.calls] == ["order", "payment"]
    assert [message.role for message in result.messages] == [
        "user",
        "assistant",
        "tool",
        "tool",
        "tool",
    ]
    replies = [m.tool_result for m in result.messages if m.tool_result is not None]
    assert [item.tool_call_id for item in replies] == ["log-0", "log-1", "log-2"]
    assert [item.result for item in replies] == ["A", "B", None]
    assert replies[-1].status == "error" and replies[-1].error_code == "budget_exceeded"


def test_three_demo_tools_share_remaining_budget_across_rounds() -> None:
    """上一轮已占一个名额，下一轮三个不同工具仍必须使用同一调查的剩余额度。"""
    tools = create_demo_tools()
    batch = Message(
        role="assistant",
        tool_calls=[
            ToolCall(tool_call_id=tool.name, name=tool.name, arguments={"service": "payment"})
            for tool in tools
        ],
    )
    model = FakeLLM(request("order"), batch)
    result = AgentLoop(model, tools, limits=ExecutionLimits(max_tool_calls=3)).run("调查")
    assert result.stop_reason == "max_tool_calls" and len(model.histories) == 2
    assert (result.tool_call_count, result.stats.tool_execution_count) == (4, 3)
    records = [m.tool_result for m in result.messages[-3:] if m.tool_result]
    assert [item.tool_call_id for item in records] == [tool.name for tool in tools]
    assert [item.error_code for item in records] == [None, None, "budget_exceeded"]


def test_timeout_during_validation_prevents_tool_start() -> None:
    """参数校验与实际执行之间需要再次确认时间预算。"""
    clock = FakeClock()

    class SlowValidation(LogQuery):
        """模拟耗尽剩余时间的参数校验。"""

        @field_validator("service")
        @classmethod
        def validate_service(cls, value: str) -> str:
            """推进模拟时钟至截止时刻。"""
            clock.now += 1
            return value

    tool = FakeTool({})
    tool.parameters = SlowValidation
    model = FakeLLM(request("order"))
    result = AgentLoop(model, [tool], limits=ExecutionLimits(timeout_seconds=1), clock=clock).run(
        "排查"
    )
    assert not tool.calls and result.stats.tool_execution_count == 0
    assert result.stop_reason == "timeout" and result.tool_call_count == 1
    feedback = result.messages[-1].tool_result
    assert (
        feedback and feedback.tool_call_id == "log-0" and feedback.error_code == "budget_exceeded"
    )


def test_defaults_and_invalid_limits() -> None:
    """执行限制拒绝布尔值、负数和非有限时限，重试允许显式关闭。"""
    assert ExecutionLimits().model_dump() == {
        "max_steps": 10,
        "max_tool_calls": 30,
        "max_total_tokens": None,
        "timeout_seconds": 120,
        "tool_timeout_seconds": 30,
        "max_retries": 2,
    }
    assert ExecutionLimits(max_retries=0).max_retries == 0
    with pytest.raises(ValidationError, match="助手消息"):
        Message(role="user", content="问题", usage=TokenUsage(total_tokens=1))
    for key, value in [
        ("max_steps", 0),
        ("max_tool_calls", -1),
        ("max_total_tokens", 0),
        ("timeout_seconds", float("inf")),
        ("tool_timeout_seconds", 0),
        ("max_retries", -1),
        ("max_steps", True),
    ]:
        with pytest.raises(ValidationError):
            ExecutionLimits.model_validate({key: value})


def test_tokens_accumulate_and_final_answer_survives_limit() -> None:
    """已得到有效答案时，即使这轮用量超过阈值也保留答案。"""
    model = FakeLLM(
        request("order", usage=TokenUsage(prompt_tokens=3, completion_tokens=2, total_tokens=5)),
        Message(
            role="assistant",
            content="完成",
            usage=TokenUsage(prompt_tokens=7, completion_tokens=1, total_tokens=8),
        ),
    )
    result = AgentLoop(
        model, [FakeTool({"order": "OK"})], limits=ExecutionLimits(max_total_tokens=10)
    ).run("调查")
    assert result.final_answer == "完成" and result.stop_reason == "final_answer"
    assert result.stats.usage_complete
    assert result.stats.usage == TokenUsage(prompt_tokens=10, completion_tokens=3, total_tokens=13)


def test_partial_usage_counts_only_reported_values() -> None:
    """缺报不会抹掉已知统计，达到阈值后不再执行新请求。"""
    model = FakeLLM(
        request("order", usage=TokenUsage(prompt_tokens=3, total_tokens=4)),
        request("payment"),
        request("gateway", usage=TokenUsage(total_tokens=6)),
    )
    result = AgentLoop(
        model,
        [FakeTool({"order": "A", "payment": "B"})],
        limits=ExecutionLimits(max_total_tokens=10),
    ).run("调查")
    assert result.stop_reason == "max_tokens"
    assert result.stats.usage == TokenUsage(prompt_tokens=3, total_tokens=10)
    assert not result.stats.usage_complete
    assert result.stats.model_call_count == 3 and result.stats.tool_execution_count == 2
    last = result.messages[-1].tool_result
    assert last and last.tool_call_id == "log-0" and last.error_code == "budget_exceeded"


def test_tool_budget_counts_invalid_calls_and_exact_boundary() -> None:
    """查找和校验失败也占用请求配额，恰好达到上限后停止调查。"""
    first = Message(
        role="assistant",
        tool_calls=[
            ToolCall(tool_call_id="a", name="missing"),
            ToolCall(tool_call_id="b", name="query_logs"),
        ],
    )
    model = FakeLLM(first, request("payment"))
    tool = FakeTool({"payment": RuntimeError("工具失败")})
    result = AgentLoop(model, [tool], limits=ExecutionLimits(max_tool_calls=3)).run("调查")
    assert result.stop_reason == "max_tool_calls"
    assert result.stats.tool_call_count == 3 and result.stats.tool_execution_count == 1
    assert [m.tool_result.error_code for m in result.messages if m.tool_result] == [
        "unknown_tool",
        "invalid_arguments",
        "execution_error",
    ]


def test_duplicate_detection_uses_validated_arguments_and_is_per_run() -> None:
    """默认值与参数顺序不影响签名，换服务、换条件或再次 run 都允许执行。"""
    calls = [
        ToolCall(tool_call_id=str(i), name="query_logs", arguments=args)
        for i, args in enumerate(
            [
                {"service": "payment"},
                {"limit": 10, "service": "payment"},
                {"service": "payment", "limit": 10},
                {"service": "payment"},
                {"service": "payment"},
                {"service": "order"},
                {"service": "payment", "limit": 5},
            ]
        )
    ]
    final = Message(role="assistant", content="结束")
    model = FakeLLM(
        Message(role="assistant", tool_calls=calls[:2]),
        Message(role="assistant", tool_calls=calls[2:]),
        request("payment", "payment", "payment"),
        final,
        request("payment"),
        final,
    )
    tool = FakeTool({"payment": "A", "order": "B"})
    loop = AgentLoop(model, [tool])
    result = loop.run("第一轮")
    errors = [m.tool_result for m in model.histories[2] if m.tool_result and m.tool_result.error]
    assert [item.tool_call_id for item in errors] == ["3", "4"]
    assert all(item.error_code == "duplicate_call" and "调整" in str(item.error) for item in errors)
    assert result.stats.tool_execution_count == len(tool.calls) == 8
    assert result.stats.tool_call_count == 10
    again = loop.run("再次调查")
    assert again.stats.tool_execution_count == 1 and again.stats.model_request_count == 2
    assert not again.stats.usage_complete and again.stats.usage == TokenUsage()
    assert result.stats.tool_execution_count == 8


def test_reuse_resets_deadline_retries_and_token_totals() -> None:
    """前次的耗时、预算耗尽及缺报标记都不能影响下次运行。"""
    clock = FakeClock()
    usage = TokenUsage(prompt_tokens=2, completion_tokens=1, total_tokens=3)
    model = FakeLLM(
        LLMTimeoutError(),
        request("order", usage=usage),
        Message(role="assistant", content="已完成", usage=usage),
    )
    loop = AgentLoop(
        model,
        limits=ExecutionLimits(max_total_tokens=3, timeout_seconds=4),
        clock=clock,
        sleep=clock.sleep,
    )
    first = loop.run("第一次")
    clock.now += 100
    second = loop.run("第二次")
    assert first.stop_reason == "max_tokens" and second.stop_reason == "final_answer"
    assert first.stats.retry_count == 1 and second.stats.retry_count == 0
    assert not first.stats.usage_complete and second.stats.usage_complete
    assert first.stats.usage == second.stats.usage == usage
    assert first.stats.elapsed_seconds == 1 and second.stats.elapsed_seconds == 0
    assert model.timeouts == [4, 3, 4]


def test_retry_is_within_one_step_and_does_not_replay_tools() -> None:
    """成功工具只执行一次，请求重试使用同一份历史，不扣减额外模型轮数。"""
    clock = FakeClock()
    tool = FakeTool({"payment": "A"})
    model = FakeLLM(
        request("payment"),
        LLMConnectionError(),
        LLMTimeoutError(),
        Message(role="assistant", content="完成"),
    )
    result = AgentLoop(model, [tool], max_steps=2, clock=clock, sleep=clock.sleep).run("调查")
    assert len(tool.calls) == 1 and len(result.messages) == 4
    assert result.final_answer == "完成"
    assert result.model_call_count == result.stats.model_call_count == 2
    assert result.stats.model_request_count == 4 and result.stats.retry_count == 2
    assert model.histories[1] == model.histories[2] == model.histories[3]
    assert clock.waits == [1.0, 2.0]
    assert model.timeouts == [120, 120, 119, 117]
    assert result.stats.elapsed_seconds == 3


@pytest.mark.parametrize("error", [LLMConnectionError, LLMTimeoutError, LLMRateLimitError])
def test_retry_exhaustion_propagates_last_error(error: type[Exception]) -> None:
    """耗尽两次额外重试，原有的模型异常类型仍交给调用方。"""
    clock = FakeClock()

    def fail(messages: Sequence[Message]) -> Message:
        """报告一次可恢复错误。"""
        raise error("重试失败")

    model = FakeLLM(fail, fail, fail)
    with pytest.raises(error, match="重试失败"):
        AgentLoop(model, clock=clock, sleep=clock.sleep).run("调查")
    assert len(model.histories) == 3 and clock.waits == [1, 2]


def test_permanent_errors_and_disabled_retries_never_wait() -> None:
    """认证、配置、协议、额度和永久请求错误均直接向上抛出。"""
    clock = FakeClock()
    for error in (
        LLMAuthenticationError(),
        LLMConfigurationError(),
        LLMInvalidResponseError(),
        LLMUnsupportedToolError(),
        LLMRateLimitError("无额度", retryable=False),
        LLMServiceError("永久错误"),
    ):
        model = FakeLLM(error)
        with pytest.raises(type(error)):
            AgentLoop(model, clock=clock, sleep=clock.sleep).run("问题")
        assert len(model.histories) == 1
    with pytest.raises(LLMTimeoutError):
        AgentLoop(
            FakeLLM(LLMTimeoutError()),
            limits=ExecutionLimits(max_retries=0),
            clock=clock,
            sleep=clock.sleep,
        ).run("问题")
    assert not clock.waits


def test_retry_cannot_cross_deadline() -> None:
    """退避期间耗尽总时限后不再请求，未发出的重试不计数。"""
    clock = FakeClock()
    model = FakeLLM(LLMConnectionError(), LLMConnectionError())
    result = AgentLoop(
        model, limits=ExecutionLimits(timeout_seconds=1.5), clock=clock, sleep=clock.sleep
    ).run("问题")
    assert result.stop_reason == "timeout" and result.final_answer is None
    assert model.timeouts == [1.5, 0.5]
    assert result.stats.model_request_count == 2 and result.stats.retry_count == 1
    assert result.stats.model_call_count == 1 and len(result.messages) == 1
    assert clock.waits == [1, 0.5] and result.stats.elapsed_seconds == 1.5


def test_timeout_after_response_preserves_usage_and_pairs_entire_batch() -> None:
    """迟到的模型结果仍记录用量，任何新工具调用都要被阻止。"""
    clock = FakeClock()

    def late_reply(messages: Sequence[Message]) -> Message:
        """模拟网络调用恰好耗尽时限。"""
        clock.now += 2
        return request("order", "payment", usage=TokenUsage(total_tokens=7))

    tool = FakeTool({})
    result = AgentLoop(
        FakeLLM(late_reply), [tool], limits=ExecutionLimits(timeout_seconds=2), clock=clock
    ).run("问题")
    assert not tool.calls and result.stop_reason == "timeout"
    assert result.stats.usage.total_tokens == 7
    assert [m.tool_result.error_code for m in result.messages if m.tool_result] == [
        "budget_exceeded",
        "budget_exceeded",
    ]


def test_tool_timeouts_are_cooperative_and_bounded_by_remaining_time() -> None:
    """同步超时在返回后判定，单个工具超时可继续，总超时停止调度。"""
    clock = FakeClock()
    timeouts = []

    class SlowTool(FakeTool):
        """接收超时提示，但模拟没有及时返回的工具。"""

        def execute_with_timeout(self, arguments: dict[str, Any], *, timeout_seconds: float) -> str:
            """记录收到的时限，并模拟超时返回。"""
            timeouts.append(timeout_seconds)
            clock.now += 3
            return self.execute(arguments)

    tool = SlowTool({"payment": "A", "order": "B"})
    model = FakeLLM(request("payment", "order", "gateway"))
    limits = ExecutionLimits(timeout_seconds=4, tool_timeout_seconds=2)
    result = AgentLoop(model, [tool], clock=clock, limits=limits).run("问题")
    assert timeouts == [2, 1]
    assert result.stop_reason == "timeout" and result.stats.elapsed_seconds == 6
    assert result.stats.tool_execution_count == len(tool.calls) == 2
    assert [m.tool_result.error_code for m in result.messages if m.tool_result] == [
        "tool_timeout",
        "tool_timeout",
        "budget_exceeded",
    ]


@pytest.mark.parametrize("late_value", ["迟到记录", RuntimeError("延迟失败")])
def test_synchronous_timeout_does_not_prevent_next_tool_or_model(
    late_value: str | Exception,
) -> None:
    """普通工具不支持中断，丢弃迟到结果；工具自身的超时异常也要结构化回填。"""
    clock = FakeClock()

    class LocalTool(FakeTool):
        """模拟不带超时接口的本地工具。"""

        def execute(self, arguments: dict[str, Any]) -> str:
            """第一个服务耗尽单次时限，之后的服务仍有调查预算。"""
            if arguments["service"] == "order":
                clock.now += 2
            return super().execute(arguments)

    tool = LocalTool({"order": late_value, "payment": TimeoutError("内部细节"), "gateway": "OK"})
    model = FakeLLM(
        request("order", "payment", "gateway"), Message(role="assistant", content="完成")
    )
    result = AgentLoop(
        model, [tool], clock=clock, limits=ExecutionLimits(tool_timeout_seconds=2)
    ).run("调查")
    assert result.stats.tool_execution_count == 3 and result.stop_reason == "final_answer"
    assert model.timeouts == [120, 118]
    late, timed_out, ok = [m.tool_result for m in model.histories[1] if m.tool_result]
    assert late.error_code == timed_out.error_code == "tool_timeout"
    assert late.result is None and "内部细节" not in str(timed_out.error)
    assert ok.result == "OK"


def test_expired_request_does_not_back_off_or_raise_a_retry_error() -> None:
    """模型自身的超时与总时限同时到达时，直接保留当前历史和实际请求数。"""
    clock = FakeClock()

    def timeout(history: Sequence[Message]) -> Message:
        """模拟请求用完剩余调查时间。"""
        clock.now += 1
        raise LLMTimeoutError()

    result = AgentLoop(
        FakeLLM(timeout), limits=ExecutionLimits(timeout_seconds=1), clock=clock, sleep=clock.sleep
    ).run("排查")
    assert result.stop_reason == "timeout" and result.stats.model_request_count == 1
    assert not clock.waits and result.stats.retry_count == 0
    assert result.messages == [Message(role="user", content="排查")]
