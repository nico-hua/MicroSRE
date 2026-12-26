"""需要显式启用并配置服务的真实模型集成测试。"""

import pytest

from microsre.agent.loop import AgentLoop
from microsre.config import load_llm_settings
from microsre.llm.openai_compatible import OpenAICompatibleClient
from tests.fakes import FakeTool


def test_live_text_answer(pytestconfig: pytest.Config) -> None:
    """手动验证真实服务能通过 AgentLoop 返回纯文本。"""
    if not pytestconfig.getoption("--run-llm-live"):
        pytest.skip("未启用 --run-llm-live")

    settings = load_llm_settings()
    with OpenAICompatibleClient(settings=settings) as client:
        agent = AgentLoop(llm=client, max_retries=settings.max_retries)
        result = agent.run("请用一句话介绍微服务架构。")

    assert result.stop_reason == "final_answer"
    assert result.final_answer and result.final_answer.strip()
    assert (result.model_call_count, result.tool_call_count) == (1, 0)


def test_live_function_calling(pytestconfig: pytest.Config) -> None:
    """验证真实模型能请求本地 FakeTool，并根据回填的支付日志回答。"""
    if not pytestconfig.getoption("--run-llm-live"):
        pytest.skip("未启用 --run-llm-live")

    log = "Redis connection refused"
    tool = FakeTool({"payment": log})
    settings = load_llm_settings()
    with OpenAICompatibleClient(settings=settings) as client:
        agent = AgentLoop(llm=client, tools=[tool], max_steps=2, max_retries=settings.max_retries)
        result = agent.run(
            "请先调用一次 fake_logs，参数 service 为 payment。"
            "收到结果后直接回答，原样引用日志并简述支付服务遇到的问题。"
        )

    assert (result.model_call_count, result.tool_call_count) == (2, 1)
    assert [call["service"] for call in tool.calls] == ["payment"]
    _, request, observation, _ = result.messages
    (call,) = request.tool_calls
    assert call.name == "fake_logs"
    feedback = observation.tool_result
    assert feedback is not None and feedback.tool_call_id == call.tool_call_id
    assert feedback.status == "success" and feedback.result == log
    assert result.stop_reason == "final_answer"
    assert result.final_answer and log in result.final_answer
