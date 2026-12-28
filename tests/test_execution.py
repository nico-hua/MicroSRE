"""离线检验轮数、统计口径、重试和工具超时。"""

from collections.abc import Sequence
from typing import Any

import pytest
from pydantic import ValidationError, field_validator

from microsre.agent.loop import AgentLoop
from microsre.agent.messages import Message, ToolCall
from microsre.agent.stats import TokenUsage
from microsre.config import AgentConfig
from microsre.context.manager import ContextManager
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
from microsre.tools.registry import ToolRegistry
from tests.fakes import FakeClock, FakeLLM, FakeTool, LogQuery


def request(*services: str, usage: TokenUsage | None = None) -> Message:
    """按参数顺序请求多次日志，调用标识仅在当轮唯一。"""
    return Message(
        role="assistant",
        tool_calls=[
            ToolCall(tool_call_id=f"log-{i}", name="fake_logs", arguments={"service": service})
            for i, service in enumerate(services)
        ],
        usage=usage,
    )


def test_all_requests_run_even_when_last_batch_exceeds_thirty() -> None:
    """并发数不限制整批大小，最后一轮也要按原标识回填全部结果。"""
    services = [f"service-{i}" for i in range(32)]
    model = FakeLLM(request("order"), request(*services))
    tool = FakeTool({"order": "OK", **{name: name for name in services}})
    result = AgentLoop(
        model,
        registry=ToolRegistry([tool]),
        config=AgentConfig(max_steps=2),
        context_manager=ContextManager(),
    ).run("调查")
    assert result.stop_reason == "max_steps" and result.final_answer is None
    assert len(model.histories) == result.model_call_count == result.stats.model_request_count == 2
    assert result.tool_call_count == result.stats.tool_call_count == 33
    assert result.stats.tool_execution_count == 33
    assert [call["service"] for call in tool.calls] == ["order", *services]
    assert [m.role for m in result.messages] == [
        "system",
        "user",
        "assistant",
        "tool",
        "assistant",
    ] + ["tool"] * len(services)
    replies = [m.tool_result for m in result.messages[5:] if m.tool_result]
    assert [item.tool_call_id for item in replies] == [f"log-{i}" for i in range(len(services))]
    assert [item.result for item in replies] == services


def test_three_different_tools_run_across_rounds() -> None:
    """上一轮已查日志，接下来仍可批量执行不同工具，并按原顺序回填。"""
    tools = [
        FakeTool({"order": "order-data", "payment": "first"}),
        FakeTool({"payment": "second"}, name="fake_events"),
        FakeTool({"payment": "third"}, name="fake_reports"),
    ]
    batch = Message(
        role="assistant",
        tool_calls=[
            ToolCall(tool_call_id=tool.name, name=tool.name, arguments={"service": "payment"})
            for tool in tools
        ],
    )
    model = FakeLLM(request("order"), batch, Message(role="assistant", content="完成"))
    result = AgentLoop(
        model, registry=ToolRegistry(tools), config=AgentConfig(), context_manager=ContextManager()
    ).run("调查")
    assert result.stop_reason == "final_answer" and len(model.histories) == 3
    assert (result.tool_call_count, result.stats.tool_execution_count) == (4, 4)
    records = [m.tool_result for m in model.histories[2][-3:] if m.tool_result]
    assert [item.tool_call_id for item in records] == [tool.name for tool in tools]
    assert [item.error_code for item in records] == [None, None, None]
    assert [item.result for item in records] == ["first", "second", "third"]


def test_validation_time_counts_toward_elapsed_time_only(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """工具的单次超时从实际开始执行时算起。"""
    clock = FakeClock()
    monkeypatch.setattr("microsre.agent.loop.monotonic", clock)

    class SlowValidation(LogQuery):
        """模拟耗时的参数校验。"""

        @field_validator("service")
        @classmethod
        def validate_service(cls, value: str) -> str:
            """在工具开始执行之前推进时钟。"""
            clock.now += 125
            return value

    tool = FakeTool({"order": "OK"})
    tool.parameters = SlowValidation
    model = FakeLLM(request("order"), Message(role="assistant", content="完成"))
    result = AgentLoop(
        model,
        registry=ToolRegistry([tool], clock=clock),
        config=AgentConfig(),
        context_manager=ContextManager(),
    ).run("排查")
    assert len(tool.calls) == result.stats.tool_execution_count == 1
    assert result.stop_reason == "final_answer" and result.stats.elapsed_seconds == 125
    feedback = model.histories[1][-1].tool_result
    assert feedback and feedback.tool_call_id == "log-0" and feedback.result == "OK"


def test_default_steps_and_invalid_options() -> None:
    """默认允许十轮，轮数和重试次数拒绝布尔值、浮点数与越界值。"""
    model = FakeLLM(*(request(str(i)) for i in range(10)))
    result = AgentLoop(
        model, registry=ToolRegistry(), config=AgentConfig(), context_manager=ContextManager()
    ).run("调查")
    assert result.model_call_count == 10 and result.stop_reason == "max_steps"
    with pytest.raises(ValidationError, match="助手消息"):
        Message(role="user", content="问题", usage=TokenUsage(total_tokens=1))
    for key, value in [
        ("max_steps", 0),
        ("max_steps", True),
        ("max_steps", 1.5),
        ("max_retries", -1),
        ("max_retries", True),
        ("max_retries", 1.0),
    ]:
        with pytest.raises(ValueError, match=key):
            AgentLoop(
                FakeLLM(),
                registry=ToolRegistry(),
                config=AgentConfig(**{key: value}),
                context_manager=ContextManager(),
            )


def test_tokens_accumulate_without_blocking_either_turn() -> None:
    """高用量仅影响统计，仍执行工具并取得下一轮的最终回答。"""
    model = FakeLLM(
        request(
            "order",
            usage=TokenUsage(prompt_tokens=1_000_000, completion_tokens=2, total_tokens=1_000_002),
        ),
        Message(
            role="assistant",
            content="完成",
            usage=TokenUsage(prompt_tokens=7, completion_tokens=1, total_tokens=8),
        ),
    )
    result = AgentLoop(
        model,
        registry=ToolRegistry([FakeTool({"order": "OK"})]),
        config=AgentConfig(),
        context_manager=ContextManager(),
    ).run("调查")
    assert result.final_answer == "完成" and result.stop_reason == "final_answer"
    assert result.stats.usage_complete and result.stats.tool_execution_count == 1
    assert result.stats.usage == TokenUsage(
        prompt_tokens=1_000_007, completion_tokens=3, total_tokens=1_000_010
    )


def test_partial_usage_counts_only_reported_values() -> None:
    """缺报不会抹掉已知统计，最后一轮照常执行。"""
    model = FakeLLM(
        request("order", usage=TokenUsage(prompt_tokens=3, total_tokens=4)),
        request("payment"),
        request("gateway", usage=TokenUsage(total_tokens=6)),
    )
    result = AgentLoop(
        model,
        registry=ToolRegistry([FakeTool({"order": "A", "payment": "B", "gateway": "C"})]),
        config=AgentConfig(max_steps=3),
        context_manager=ContextManager(),
    ).run("调查")
    assert result.stop_reason == "max_steps"
    assert result.stats.usage == TokenUsage(prompt_tokens=3, total_tokens=10)
    assert not result.stats.usage_complete
    assert result.stats.model_call_count == 3 and result.stats.tool_execution_count == 3
    last = result.messages[-1].tool_result
    assert last and last.tool_call_id == "log-0" and last.result == "C"


def test_invalid_requests_are_not_counted_as_executions() -> None:
    """查找和校验失败只计入请求数，执行后报错仍算实际执行。"""
    first = Message(
        role="assistant",
        tool_calls=[
            ToolCall(tool_call_id="a", name="missing"),
            ToolCall(tool_call_id="b", name="fake_logs"),
        ],
    )
    model = FakeLLM(first, request("payment"))
    tool = FakeTool({"payment": RuntimeError("工具失败")})
    result = AgentLoop(
        model,
        registry=ToolRegistry([tool]),
        config=AgentConfig(max_steps=2),
        context_manager=ContextManager(),
    ).run("调查")
    assert result.stop_reason == "max_steps"
    assert result.stats.tool_call_count == 3 and result.stats.tool_execution_count == 1
    assert [m.tool_result.error_code for m in result.messages if m.tool_result] == [
        "unknown_tool",
        "invalid_arguments",
        "execution_error",
    ]


def test_duplicate_detection_uses_validated_arguments_and_is_per_run() -> None:
    """默认值与参数顺序不影响签名，换服务、换条件或再次 run 都允许执行。"""
    calls = [
        ToolCall(tool_call_id=str(i), name="fake_logs", arguments=args)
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
    loop = AgentLoop(
        model, registry=ToolRegistry([tool]), config=AgentConfig(), context_manager=ContextManager()
    )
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


def test_reuse_resets_retries_elapsed_and_token_totals(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """前次的轮数、耗时和缺报标记都不能影响下次运行。"""
    clock = FakeClock()
    monkeypatch.setattr("microsre.agent.loop.monotonic", clock)
    usage = TokenUsage(prompt_tokens=2, completion_tokens=1, total_tokens=3)
    model = FakeLLM(
        LLMTimeoutError(),
        request("order", usage=usage),
        Message(role="assistant", content="已完成", usage=usage),
    )
    loop = AgentLoop(
        model.with_retry_options(sleep=clock.sleep),
        registry=ToolRegistry(),
        config=AgentConfig(max_steps=1),
        context_manager=ContextManager(),
    )
    first = loop.run("第一次")
    clock.now += 100
    second = loop.run("第二次")
    assert first.stop_reason == "max_steps" and second.stop_reason == "final_answer"
    assert first.stats.retry_count == 1 and second.stats.retry_count == 0
    assert not first.stats.usage_complete and second.stats.usage_complete
    assert first.stats.usage == second.stats.usage == usage
    assert first.stats.elapsed_seconds == 1 and second.stats.elapsed_seconds == 0
    assert first.stats.model_request_count == 2 and second.stats.model_request_count == 1


def test_retry_is_within_one_step_and_does_not_replay_tools(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """成功工具只执行一次，请求重试使用同一份历史，不扣减额外模型轮数。"""
    clock = FakeClock()
    monkeypatch.setattr("microsre.agent.loop.monotonic", clock)
    tool = FakeTool({"payment": "A"})
    model = FakeLLM(
        request("payment"),
        LLMConnectionError(),
        LLMTimeoutError(),
        Message(role="assistant", content="完成"),
    )
    result = AgentLoop(
        model.with_retry_options(sleep=clock.sleep),
        registry=ToolRegistry([tool], clock=clock),
        config=AgentConfig(max_steps=2),
        context_manager=ContextManager(),
    ).run("调查")
    assert len(tool.calls) == 1 and len(result.messages) == 5
    assert result.final_answer == "完成"
    assert result.model_call_count == result.stats.model_call_count == 2
    assert result.stats.model_request_count == 4 and result.stats.retry_count == 2
    assert model.histories[1] == model.histories[2] == model.histories[3]
    assert clock.waits == [1.0, 2.0]
    assert result.stats.elapsed_seconds == 3


@pytest.mark.parametrize("error", [LLMConnectionError, LLMTimeoutError, LLMRateLimitError])
def test_retry_exhaustion_propagates_last_error(
    monkeypatch: pytest.MonkeyPatch, error: type[Exception]
) -> None:
    """耗尽两次额外重试，原有的模型异常类型仍交给调用方。"""
    clock = FakeClock()
    monkeypatch.setattr("microsre.agent.loop.monotonic", clock)

    def fail(messages: Sequence[Message]) -> Message:
        """报告一次可恢复错误。"""
        raise error("重试失败")

    model = FakeLLM(fail, fail, fail)
    with pytest.raises(error, match="重试失败"):
        AgentLoop(
            model.with_retry_options(sleep=clock.sleep),
            registry=ToolRegistry(),
            config=AgentConfig(),
            context_manager=ContextManager(),
        ).run("调查")
    assert len(model.histories) == 3 and clock.waits == [1, 2]


def test_permanent_errors_and_disabled_retries_never_wait(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """认证、配置、协议、额度和永久请求错误均直接向上抛出。"""
    clock = FakeClock()
    monkeypatch.setattr("microsre.agent.loop.monotonic", clock)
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
            AgentLoop(
                model.with_retry_options(sleep=clock.sleep),
                registry=ToolRegistry(),
                config=AgentConfig(),
                context_manager=ContextManager(),
            ).run("问题")
        assert len(model.histories) == 1
    with pytest.raises(LLMTimeoutError):
        AgentLoop(
            FakeLLM(LLMTimeoutError()).with_retry_options(sleep=clock.sleep),
            registry=ToolRegistry(),
            config=AgentConfig(max_retries=0),
            context_manager=ContextManager(),
        ).run("问题")
    assert not clock.waits


def test_slow_model_can_still_retry_and_execute_tools(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """请求、退避与工具执行均计入耗时，调查时长不会缩短退避或触发停止。"""
    clock = FakeClock()
    monkeypatch.setattr("microsre.agent.loop.monotonic", clock)

    def timeout(history: Sequence[Message]) -> Message:
        """在模拟时钟上经过两分钟后收到一次可恢复的模型超时。"""
        clock.now += 120
        raise LLMTimeoutError()

    model = FakeLLM(
        timeout,
        LLMConnectionError(),
        request("order", "payment", usage=TokenUsage(total_tokens=7)),
        Message(role="assistant", content="完成"),
    )
    tool = FakeTool({"order": "A", "payment": "B"})
    result = AgentLoop(
        model.with_retry_options(sleep=clock.sleep),
        registry=ToolRegistry([tool], clock=clock),
        config=AgentConfig(),
        context_manager=ContextManager(),
    ).run("调查")
    assert clock.waits == [1, 2] and result.stats.elapsed_seconds == 123
    assert result.stats.model_request_count == 4 and result.stats.retry_count == 2
    assert result.stats.model_call_count == 2 and result.stop_reason == "final_answer"
    assert result.stats.usage.total_tokens == 7 and not result.stats.usage_complete
    replies = [m.tool_result for m in model.histories[-1] if m.tool_result]
    assert [(item.tool_call_id, item.result) for item in replies] == [
        ("log-0", "A"),
        ("log-1", "B"),
    ]


@pytest.mark.parametrize(
    "value", [None, True, False, 0, -1, "30", float("nan"), float("inf"), float("-inf")]
)
def test_invalid_tool_timeout_fails_before_first_request(value: object) -> None:
    """装配工具时就拒绝非法超时，避免进入调查后才静默回退到默认值。"""
    tool = FakeTool({})
    tool.timeout_seconds = value
    with pytest.raises(ValueError, match="timeout_seconds"):
        ToolRegistry([tool])


def test_timeout_cannot_be_declared_as_a_model_parameter() -> None:
    """工具不能把执行时限错误地暴露给模型。"""

    class BadQuery(LogQuery):
        """模拟混入执行元数据的参数定义。"""

        timeout_seconds: float = 30.0

    tool = FakeTool({})
    tool.parameters = BadQuery
    with pytest.raises(ValueError, match="timeout_seconds"):
        ToolRegistry([tool])


def test_timeouts_are_local_to_each_tool_and_hidden_from_the_model(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """同批调用分别使用默认值、类属性和实例属性，每个工具都收到自己的完整时限。"""
    clock = FakeClock()
    monkeypatch.setattr("microsre.agent.loop.monotonic", clock)
    timeouts = []

    class TimedTool(FakeTool):
        """记录 I/O 接收的超时参数。"""

        def execute_with_timeout(self, arguments: dict[str, Any], *, timeout_seconds: float) -> str:
            """三个工具模拟相同耗时，以验证各自的超时边界。"""
            timeouts.append(timeout_seconds)
            clock.now += 30
            return self.execute(arguments)

    class LongTool(TimedTool):
        """为较慢的请求单独声明更长的超时。"""

        timeout_seconds = 60.0

    tools = [
        TimedTool({"payment": "A"}),
        LongTool({"payment": "B"}, "slow"),
        LongTool({"payment": "C"}, "custom"),
    ]
    tools[2].timeout_seconds = 30.5
    calls = [
        ToolCall(tool_call_id=tool.name, name=tool.name, arguments={"service": "payment"})
        for tool in tools
    ]
    model = FakeLLM(
        Message(role="assistant", tool_calls=calls), Message(role="assistant", content="完成")
    )
    result = AgentLoop(
        model,
        registry=ToolRegistry(tools, clock=clock),
        config=AgentConfig(),
        context_manager=ContextManager(),
    ).run("问题")
    assert timeouts == [30.0, 60.0, 30.5]
    assert result.stop_reason == "final_answer" and result.stats.elapsed_seconds == 90
    assert result.stats.tool_call_count == result.stats.tool_execution_count == 3
    assert "timeout_seconds" not in str(model.tools)
    replies = [m.tool_result for m in model.histories[1] if m.tool_result]
    assert [item.tool_call_id for item in replies] == [tool.name for tool in tools]
    assert [item.error_code for item in replies] == ["tool_timeout", None, None]
    assert [item.result for item in replies] == [None, "B", "C"]


@pytest.mark.parametrize("late_value", ["迟到记录", RuntimeError("延迟失败")])
def test_synchronous_timeout_does_not_prevent_next_tool_or_model(
    monkeypatch: pytest.MonkeyPatch,
    late_value: str | Exception,
) -> None:
    """普通工具迟到时丢弃结果，工具自身的超时异常也要结构化回填。"""
    clock = FakeClock()
    monkeypatch.setattr("microsre.agent.loop.monotonic", clock)

    class LocalTool(FakeTool):
        """模拟不带超时接口的本地工具。"""

        timeout_seconds = 2

        def execute(self, arguments: dict[str, Any]) -> str:
            """第一个服务耗尽单次时限，后续调用仍独立计时。"""
            if arguments["service"] == "order":
                clock.now += 2
            return super().execute(arguments)

    tool = LocalTool({"order": late_value, "payment": TimeoutError("内部细节"), "gateway": "OK"})
    model = FakeLLM(
        request("order", "payment", "gateway"), Message(role="assistant", content="完成")
    )
    result = AgentLoop(
        model,
        registry=ToolRegistry([tool], clock=clock),
        config=AgentConfig(),
        context_manager=ContextManager(),
    ).run("调查")
    assert result.stats.tool_execution_count == 3 and result.stop_reason == "final_answer"
    assert result.stats.elapsed_seconds == 2
    late, timed_out, ok = [m.tool_result for m in model.histories[1] if m.tool_result]
    assert (late.tool_call_id, timed_out.tool_call_id, ok.tool_call_id) == (
        "log-0",
        "log-1",
        "log-2",
    )
    assert late.error_code == timed_out.error_code == "tool_timeout"
    assert late.result is None and "内部细节" not in str(timed_out.error)
    assert ok.result == "OK"


def test_timeouts_count_as_executions_for_duplicate_detection() -> None:
    """重复超时三次后拒绝第四次，避免相同的慢查询反复执行。"""
    tool = FakeTool({"payment": TimeoutError()})
    model = FakeLLM(request(*(["payment"] * 4)))
    result = AgentLoop(
        model,
        registry=ToolRegistry([tool]),
        config=AgentConfig(max_steps=1),
        context_manager=ContextManager(),
    ).run("排查")
    assert result.stats.tool_execution_count == len(tool.calls) == 3
    assert result.stats.tool_call_count == 4
    assert [m.tool_result.error_code for m in result.messages if m.tool_result] == [
        "tool_timeout",
        "tool_timeout",
        "tool_timeout",
        "duplicate_call",
    ]
