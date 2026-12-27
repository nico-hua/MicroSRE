"""脱离调查循环验证模型重试、请求隔离与配置边界。"""

from collections.abc import Sequence
from copy import deepcopy

import pytest

from microsre.agent.messages import Message, ToolCall, ToolResult
from microsre.llm.base import ChatResult
from microsre.llm.exceptions import (
    LLMAuthenticationError,
    LLMConnectionError,
    LLMInvalidResponseError,
    LLMRateLimitError,
    LLMServiceError,
    LLMTimeoutError,
)
from microsre.tools.base import ToolDefinition, describe_tool
from tests.fakes import FakeClock, FakeLLM, FakeTool


def test_retry_uses_independent_inputs_and_returns_one_decision() -> None:
    """失败和成功的尝试都可改写自己的输入，不能影响调用方或下一次尝试。"""

    class EditingLLM(FakeLLM):
        """模拟客户端原地改写消息、工具调用参数和嵌套 Schema。"""

        def chat(self, messages: Sequence[Message], tools: Sequence[ToolDefinition]) -> Message:
            """保存本次尝试的副本，再模拟客户端清理输入。"""
            try:
                return super().chat(messages, tools)
            finally:
                messages[0].content = "改写"
                messages[1].tool_calls[0].arguments.clear()
                messages[2].tool_result.result["data"].clear()
                tools[0]["parameters"]["properties"].clear()

    clock = FakeClock()
    answer = Message(role="assistant", content="恢复")
    model = EditingLLM(
        LLMTimeoutError(),
        LLMConnectionError(),
        LLMServiceError(retryable=True),
        answer,
        max_retries=3,
        sleep=clock.sleep,
    )
    call = ToolCall(tool_call_id="a", name="fake_logs", arguments={"service": "order"})
    result_message = ToolResult(tool_call_id="a", status="success", result={"data": ["日志"]})
    messages = [
        Message(role="user", content="问题"),
        Message(role="assistant", tool_calls=[call]),
        Message(role="tool", tool_result=result_message),
    ]
    tools = [describe_tool(FakeTool({}))]
    original = deepcopy((messages, tools))
    result = model.chat_with_retry(messages, tools)

    assert result == ChatResult(message=answer, attempts=4)
    assert clock.waits == [1, 2, 4]
    assert (messages, tools) == original
    assert model.histories == [messages] * 4 and model.tools == [tools] * 4
    result.message.content = "调用方修改"
    assert answer.content == "恢复"


@pytest.mark.parametrize(
    "error",
    [LLMAuthenticationError(), LLMInvalidResponseError(), LLMRateLimitError(retryable=False)],
)
def test_permanent_error_after_transient_failure_stops_immediately(error: Exception) -> None:
    """即使还有重试次数，永久错误也直接保留原异常和实际请求数。"""
    clock = FakeClock()
    model = FakeLLM(LLMConnectionError(), error, sleep=clock.sleep)
    with pytest.raises(type(error)) as caught:
        model.chat_with_retry([Message(role="user", content="问题")])
    assert caught.value is error and caught.value.attempts == 2
    assert clock.waits == [1] and len(model.histories) == 2


def test_override_does_not_change_shared_client_policy() -> None:
    """临时关闭重试后，同一客户端的默认次数和等待函数保持不变。"""
    clock = FakeClock()
    first, second = LLMTimeoutError(), LLMTimeoutError()
    model = FakeLLM(first, second, Message(role="assistant", content="完成"), sleep=clock.sleep)
    question = [Message(role="user", content="问题")]
    with pytest.raises(LLMTimeoutError) as caught:
        model.with_retry_options(max_retries=0).chat_with_retry(question)
    assert caught.value is first and caught.value.attempts == 1 and not clock.waits
    assert model.chat_with_retry(question).attempts == 2
    assert clock.waits == [1]


def test_retry_exhaustion_raises_last_error_and_never_sleeps_after_it() -> None:
    """重试用完后不再等待，用户中断也不进入模型错误处理。"""
    clock = FakeClock()
    last = LLMTimeoutError()
    model = FakeLLM(
        LLMConnectionError(), last, KeyboardInterrupt(), max_retries=1, sleep=clock.sleep
    )
    question = [Message(role="user", content="问题")]
    with pytest.raises(LLMTimeoutError) as caught:
        model.chat_with_retry(question)
    assert caught.value is last and caught.value.attempts == 2
    with pytest.raises(KeyboardInterrupt):
        model.chat_with_retry(question)
    assert clock.waits == [1] and len(model.histories) == 3
