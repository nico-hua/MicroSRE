"""需要显式启用并配置服务的真实模型集成测试。"""

from pathlib import Path

import pytest

from microsre.agent.loop import AgentLoop
from microsre.config import load_run_settings
from microsre.context.manager import ContextManager
from microsre.llm.openai_compatible import OpenAICompatibleClient
from microsre.session import SessionManager
from microsre.tools.registry import ToolRegistry
from tests.fakes import FakeTool


def test_live_text_answer(pytestconfig: pytest.Config, tmp_path: Path) -> None:
    """手动验证真实服务能通过 AgentLoop 返回纯文本。"""
    if not pytestconfig.getoption("--run-llm-live"):
        pytest.skip("未启用 --run-llm-live")

    settings, config = load_run_settings()
    with OpenAICompatibleClient(settings=settings) as client:
        agent = AgentLoop(
            llm=client,
            registry=ToolRegistry([]),
            session_manager=SessionManager(tmp_path),
            config=config,
            context_manager=ContextManager(),
        )
        result = agent.run("请用一句话介绍微服务架构。")

    assert result.stop_reason == "final_answer"
    assert result.final_answer and result.final_answer.strip()
    assert (result.model_call_count, result.tool_call_count) == (1, 0)


def test_live_function_calling(pytestconfig: pytest.Config, tmp_path: Path) -> None:
    """验证真实模型能请求本地 FakeTool，并根据回填的支付日志回答。"""
    if not pytestconfig.getoption("--run-llm-live"):
        pytest.skip("未启用 --run-llm-live")

    log = "Redis connection refused"
    tool = FakeTool({"payment": log})
    settings, config = load_run_settings(max_steps=2)
    with OpenAICompatibleClient(settings=settings) as client:
        agent = AgentLoop(
            llm=client,
            registry=ToolRegistry([tool]),
            session_manager=SessionManager(tmp_path),
            config=config,
            context_manager=ContextManager(),
        )
        result = agent.run(
            "请先调用一次 fake_logs，参数 service 为 payment。"
            "收到结果后直接回答，原样引用日志并简述支付服务遇到的问题。"
        )

    assert (result.model_call_count, result.tool_call_count) == (2, 1)
    assert [call["service"] for call in tool.calls] == ["payment"]
    system, user, request, observation, _ = result.messages
    assert system.role == "system" and user.role == "user"
    (call,) = request.tool_calls
    assert call.name == "fake_logs"
    feedback = observation.tool_result
    assert feedback is not None and feedback.tool_call_id == call.tool_call_id
    assert feedback.status == "success" and feedback.result == log
    assert result.stop_reason == "final_answer"
    assert result.final_answer and log in result.final_answer
