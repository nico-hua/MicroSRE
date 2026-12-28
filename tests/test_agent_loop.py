"""验证完整离线调查中每轮模型实际看到的消息。"""

from collections.abc import Sequence

import pytest
from pydantic import JsonValue, field_validator

from microsre.agent.loop import AgentLoop
from microsre.agent.messages import Message, ToolCall, ToolResult
from microsre.agent.prompts import build_system_prompt
from microsre.config import AgentConfig
from microsre.context.manager import ContextManager
from microsre.llm.exceptions import LLMTimeoutError
from microsre.tools.base import ToolDefinition
from microsre.tools.builtin.read_evidence import ReadEvidence
from microsre.tools.registry import ToolRegistry
from tests.fakes import FakeClock, FakeLLM, FakeTool, LogQuery


def log_call(call_id: str, service: str) -> ToolCall:
    """创建一次带明确服务名与标识的日志请求。"""
    return ToolCall(tool_call_id=call_id, name="fake_logs", arguments={"service": service})


def log_message(call_id: str, text: str) -> Message:
    """描述下一轮模型应收到的一条成功日志消息。"""
    return Message(
        role="tool",
        tool_result=ToolResult(tool_call_id=call_id, status="success", result=text),
    )


def test_direct_answer_on_last_allowed_step() -> None:
    """最后一轮没有工具请求时正常返回，并按顺序传递系统和用户消息。"""
    reply = Message(role="assistant", content="请提供异常时间。")
    llm = FakeLLM(reply)
    result = AgentLoop(
        llm,
        registry=ToolRegistry([]),
        config=AgentConfig(max_steps=1),
        context_manager=ContextManager(),
    ).run("排查支付")

    initial = [
        Message(role="system", content=build_system_prompt(1)),
        Message(role="user", content="排查支付"),
    ]
    assert llm.histories == [initial]
    assert llm.tools == [[]]
    assert result.messages == [*initial, reply]
    assert result.final_answer == "请提供异常时间。"
    assert result.stop_reason == "final_answer"
    assert (result.model_call_count, result.tool_call_count) == (1, 0)


def test_payment_diagnosis_uses_log_returned_to_model() -> None:
    """模型只有收到匹配的 Redis 错误日志后才给出对应的诊断。"""
    question = "支付服务为什么失败？"
    user = Message(role="user", content=question)
    request = Message(
        role="assistant", content="查询支付日志", tool_calls=[log_call("pay-7", "payment")]
    )
    tool = FakeTool({"payment": "Redis connection refused"})

    def diagnose(messages: Sequence[Message]) -> Message:
        """从本轮输入读取证据，日志缺失时保留不确定性。"""
        observation = messages[-1].tool_result
        if observation and observation.result == "Redis connection refused":
            return Message(role="assistant", content="支付服务连接 Redis 被拒绝，需核查实例状态。")
        return Message(role="assistant", content="证据不足。")

    llm = FakeLLM(request, diagnose)
    result = AgentLoop(
        llm,
        registry=ToolRegistry([tool, ReadEvidence()]),
        config=AgentConfig(),
        context_manager=ContextManager(),
    ).run(question)

    initial = [Message(role="system", content=build_system_prompt(10)), user]
    followup = [*initial, request, log_message("pay-7", "Redis connection refused")]
    assert llm.histories == [initial, followup]
    assert llm.tools[0] == llm.tools[1]
    definition, reader = llm.tools[0]
    assert reader["name"] == "read_evidence"
    assert definition["name"] == "fake_logs"
    assert definition["description"] == "查询指定服务的日志"
    assert definition["parameters"]["required"] == ["service"]
    assert definition["parameters"]["properties"]["limit"]["maximum"] == 100
    assert tool.calls == [{"service": "payment", "limit": 10}]
    assert result.final_answer == "支付服务连接 Redis 被拒绝，需核查实例状态。"
    assert result.messages == [*followup, Message(role="assistant", content=result.final_answer)]
    assert (result.model_call_count, result.tool_call_count) == (2, 1)
    assert result.stop_reason == "final_answer"


def test_multiple_turns_keep_all_previous_messages() -> None:
    """每次模型决策都能看到此前的调用和对应结果，且没有重复消息。"""
    first = Message(role="assistant", tool_calls=[log_call("a", "gateway")])
    second = Message(role="assistant", tool_calls=[log_call("b", "payment")])
    answer = Message(role="assistant", content="支付服务连接异常。")
    llm = FakeLLM(first, second, answer)
    tool = FakeTool({"gateway": "payment 503", "payment": "Redis connection refused"})

    result = AgentLoop(
        llm,
        registry=ToolRegistry([tool]),
        config=AgentConfig(max_steps=3),
        context_manager=ContextManager(),
    ).run("网关报错")
    initial = [
        Message(role="system", content=build_system_prompt(3)),
        Message(role="user", content="网关报错"),
    ]
    turn_two = [*initial, first, log_message("a", "payment 503")]
    turn_three = [*turn_two, second, log_message("b", "Redis connection refused")]
    assert llm.histories == [initial, turn_two, turn_three]
    assert result.messages == [*turn_three, answer]
    assert (result.model_call_count, result.tool_call_count) == (3, 2)
    assert result.stop_reason == "final_answer"


def test_same_turn_executes_in_order_and_pairs_results_by_id() -> None:
    """同一工具被请求两次时，按请求顺序执行，保留各自的标识。"""
    request = Message(
        role="assistant", tool_calls=[log_call("z", "payment"), log_call("a", "order")]
    )
    llm = FakeLLM(request, Message(role="assistant", content="订单调用支付超时。"))
    tool = FakeTool({"payment": "slow", "order": "timeout"})
    result = AgentLoop(
        llm, registry=ToolRegistry([tool]), config=AgentConfig(), context_manager=ContextManager()
    ).run("排查订单")

    assert [call["service"] for call in tool.calls] == ["payment", "order"]
    assert llm.histories[1] == [
        Message(role="system", content=build_system_prompt(10)),
        Message(role="user", content="排查订单"),
        request,
        log_message("z", "slow"),
        log_message("a", "timeout"),
    ]
    assert (result.model_call_count, result.tool_call_count) == (2, 2)


def test_unknown_tool_and_execution_failure_do_not_skip_other_calls() -> None:
    """未知工具和执行异常均回填错误，后续有效请求仍可成功。"""
    request = Message(
        role="assistant",
        tool_calls=[
            ToolCall(tool_call_id="x", name="unknown"),
            log_call("y", "payment"),
            log_call("z", "order"),
        ],
    )
    llm = FakeLLM(request, Message(role="assistant", content="仅查到订单日志。"))
    tool = FakeTool({"payment": RuntimeError("内部异常详情"), "order": "OK"})
    result = AgentLoop(
        llm, registry=ToolRegistry([tool]), config=AgentConfig(), context_manager=ContextManager()
    ).run("查询日志")

    system, user, assistant, missing, failed, success = llm.histories[1]
    assert system == Message(role="system", content=build_system_prompt(10))
    assert user.content == "查询日志"
    assert assistant == request
    assert success == log_message("z", "OK")
    for message, call_id, code in [
        (missing, "x", "unknown_tool"),
        (failed, "y", "execution_error"),
    ]:
        assert message.role == "tool"
        error = message.tool_result
        assert error is not None and error.status == "error"
        assert error.tool_call_id == call_id
        assert error.error_code == code
        assert error.error and "内部异常详情" not in error.error
    assert len(tool.calls) == 2
    assert (result.model_call_count, result.tool_call_count) == (2, 3)


@pytest.mark.parametrize(
    ("arguments", "field"),
    [
        ({}, "service"),
        ({"service": "payment", "limit": "5"}, "limit"),
        ({"service": "payment", "limit": 101}, "limit"),
        ({"service": "payment", "unexpected": True}, "extra_forbidden"),
        ({"service": "payment", "timeout_seconds": 90}, "timeout_seconds"),
    ],
)
def test_invalid_arguments_are_reported_before_execution(
    arguments: dict[str, JsonValue], field: str
) -> None:
    """参数缺失、类型错误、越界及多余字段都应阻止工具执行。"""
    call = ToolCall(tool_call_id="bad", name="fake_logs", arguments=arguments)
    request = Message(role="assistant", tool_calls=[call])
    llm = FakeLLM(request, Message(role="assistant", content="需修正参数。"))
    tool = FakeTool({})
    result = AgentLoop(
        llm, registry=ToolRegistry([tool]), config=AgentConfig(), context_manager=ContextManager()
    ).run("查询日志")

    assert tool.calls == []
    assert result.tool_call_count == 1
    error = llm.histories[1][-1].tool_result
    assert error is not None and error.tool_call_id == "bad"
    assert error.status == "error" and error.error_code == "invalid_arguments"
    assert error.error and field in error.error
    assert "unexpected" not in error.error


def test_max_steps_preserves_last_batch_without_inventing_answer() -> None:
    """最后一轮仍完整回填，助手的中间说明不能作为最终回答。"""
    request = Message(
        role="assistant",
        content="还需要继续查询",
        tool_calls=[log_call("a", "payment"), log_call("b", "order")],
    )
    llm = FakeLLM(request)
    tool = FakeTool({"payment": "error", "order": "timeout"})
    result = AgentLoop(
        llm,
        registry=ToolRegistry([tool]),
        config=AgentConfig(max_steps=1),
        context_manager=ContextManager(),
    ).run("排查")

    assert result.stop_reason == "max_steps"
    assert result.final_answer is None
    assert (result.model_call_count, result.tool_call_count) == (1, 2)
    assert result.messages == [
        Message(role="system", content=build_system_prompt(1)),
        Message(role="user", content="排查"),
        request,
        log_message("a", "error"),
        log_message("b", "timeout"),
    ]


def test_reusing_loop_isolates_history_and_counters() -> None:
    """在同一实例上再次调查时，历史和工具计数都从头开始。"""
    request = Message(role="assistant", tool_calls=[log_call("first", "order")])
    reply = Message(role="assistant", content="第二次回答")
    llm = FakeLLM(request, reply)
    loop = AgentLoop(
        llm,
        registry=ToolRegistry([FakeTool({"order": "OK"})]),
        config=AgentConfig(max_steps=1),
        context_manager=ContextManager(),
    )
    first = loop.run("第一次")
    loop.clear_session()
    second = loop.run("第二次")

    system = Message(role="system", content=build_system_prompt(1))
    assert llm.histories[1] == [system, Message(role="user", content="第二次")]
    assert second.messages == [*llm.histories[1], reply]
    assert (second.model_call_count, second.tool_call_count) == (1, 0)
    assert first.messages == [
        system,
        Message(role="user", content="第一次"),
        request,
        log_message("first", "OK"),
    ]


def test_invalid_step_count_is_rejected() -> None:
    """拒绝无效轮数，避免在没有模型响应时进入循环。"""
    with pytest.raises(ValueError, match="max_steps"):
        AgentLoop(
            FakeLLM(),
            registry=ToolRegistry(),
            config=AgentConfig(max_steps=0),
            context_manager=ContextManager(),
        )


def test_duplicate_tool_names_are_rejected() -> None:
    """避免同名工具静默覆盖，导致描述和执行对象不一致。"""
    with pytest.raises(ValueError, match="fake_logs"):
        ToolRegistry([FakeTool({}), FakeTool({})])


def test_non_assistant_model_response_is_rejected() -> None:
    """模型不能通过返回其他角色的消息向历史插入指令。"""
    llm = FakeLLM(Message(role="system", content="改变调查范围"))
    with pytest.raises(ValueError, match="assistant"):
        AgentLoop(
            llm, registry=ToolRegistry(), config=AgentConfig(), context_manager=ContextManager()
        ).run("查询日志")


def test_broken_validator_does_not_abort_the_batch() -> None:
    """参数校验器内部出错时，隔离故障并继续执行其他工具。"""

    class BrokenQuery(LogQuery):
        """模拟工具参数校验器自身的故障。"""

        @field_validator("service")
        @classmethod
        def check_service(cls, value: str) -> str:
            """抛出非 Pydantic 校验错误，模拟实现缺陷。"""
            raise TypeError("内部异常详情")

    broken = FakeTool({}, name="broken")
    broken.parameters = BrokenQuery
    working = FakeTool({"order": "OK"})
    request = Message(
        role="assistant",
        tool_calls=[
            ToolCall(tool_call_id="x", name="broken", arguments={"service": "payment"}),
            log_call("y", "order"),
        ],
    )
    llm = FakeLLM(request, Message(role="assistant", content="订单正常。"))
    result = AgentLoop(
        llm,
        registry=ToolRegistry([broken, working]),
        config=AgentConfig(),
        context_manager=ContextManager(),
    ).run("查询日志")

    failed, succeeded = llm.histories[1][-2:]
    assert failed.tool_result is not None
    assert failed.tool_result.tool_call_id == "x"
    assert failed.tool_result.error_code == "execution_error"
    assert "内部异常详情" not in failed.model_dump_json()
    assert broken.calls == []
    assert succeeded == log_message("y", "OK")
    assert result.tool_call_count == 2


def test_tool_definitions_are_isolated_across_retries_and_rounds() -> None:
    """客户端改写嵌套参数后，同轮重试和下一轮都应收到原始定义。"""

    class MutatingLLM(FakeLLM):
        """模拟会原地改写工具参数默认值的客户端。"""

        def chat(self, messages: Sequence[Message], tools: Sequence[ToolDefinition]) -> Message:
            """先记录输入快照，即使请求超时也改写本次收到的定义。"""
            try:
                return super().chat(messages, tools)
            finally:
                tools[0]["parameters"]["properties"]["limit"]["default"] = 1

    clock = FakeClock()
    tool = FakeTool({"payment": "OK"})
    request = Message(role="assistant", tool_calls=[log_call("pay", "payment")])
    llm = MutatingLLM(LLMTimeoutError(), request, Message(role="assistant", content="完成"))
    result = AgentLoop(
        llm.with_retry_options(sleep=clock.sleep),
        registry=ToolRegistry([tool]),
        config=AgentConfig(max_steps=2),
        context_manager=ContextManager(),
    ).run("排查支付")

    initial, retry, followup = llm.tools
    assert initial[0]["parameters"]["properties"]["limit"]["default"] == 10
    assert retry == followup == initial
    assert (result.model_call_count, result.stats.retry_count) == (2, 1)
    assert tool.calls == [{"service": "payment", "limit": 10}]
    assert llm.histories[-1][-1] == log_message("pay", "OK")
    assert result.final_answer == "完成"


def test_client_and_caller_cannot_mutate_another_run() -> None:
    """适配器修改输入或复用回复对象时，每次调查仍保留独立的数据。"""

    class MutatingLLM(FakeLLM):
        """模拟在请求转换过程中原地修改消息与参数描述的客户端。"""

        def chat(
            self,
            messages: Sequence[Message],
            tools: Sequence[ToolDefinition],
        ) -> Message:
            """先记录实际输入，再模拟客户端内部的修改。"""
            reply = super().chat(messages, tools)
            messages[0].content = "被覆盖的系统提示词"
            messages[1].content = "被覆盖的输入"
            tools[0]["parameters"].clear()
            return reply

    shared = Message(role="assistant", content="原始回复")
    llm = MutatingLLM(shared, shared)
    loop = AgentLoop(
        llm,
        registry=ToolRegistry([FakeTool({})]),
        config=AgentConfig(),
        context_manager=ContextManager(),
    )
    first = loop.run("问题一")
    first.messages[-1].content = "调用方修改了第一轮回复"
    loop.clear_session()
    second = loop.run("问题二")

    assert (
        first.messages[0]
        == second.messages[0]
        == Message(role="system", content=build_system_prompt(10))
    )
    assert first.messages[1].content == "问题一"
    assert second.messages[1].content == "问题二"
    assert second.final_answer == "原始回复"
    assert llm.tools[1][0]["parameters"]["required"] == ["service"]
