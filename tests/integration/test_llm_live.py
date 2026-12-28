"""需要显式启用并配置服务的真实模型集成测试。"""

from pathlib import Path

import pytest

from microsre.config import load_config
from microsre.llm.openai_compatible import OpenAICompatibleClient
from microsre.session import SessionManager
from microsre.tools.registry import ToolRegistry
from tests.fakes import FakeTool, make_agent


def test_live_text_answer(pytestconfig: pytest.Config, tmp_path: Path) -> None:
    """手动验证真实服务能通过 AgentLoop 返回纯文本。"""
    if not pytestconfig.getoption("--run-llm-live"):
        pytest.skip("未启用 --run-llm-live")

    app_config = load_config()
    settings, config = app_config.llm, app_config.agent
    with OpenAICompatibleClient(settings=settings) as client:
        agent = make_agent(
            llm=client,
            registry=ToolRegistry([]),
            session_manager=SessionManager(tmp_path),
            config=config,
        )
        result = agent.run("请用一句话介绍微服务架构。")

    assert result.stop_reason == "final_answer"
    assert result.final_answer and result.final_answer.strip()


def test_live_function_calling(pytestconfig: pytest.Config, tmp_path: Path) -> None:
    """验证真实模型能请求本地 FakeTool，并根据回填的支付日志回答。"""
    if not pytestconfig.getoption("--run-llm-live"):
        pytest.skip("未启用 --run-llm-live")

    log = "Redis connection refused"
    tool = FakeTool({"payment": log})
    app_config = load_config()
    settings, config = app_config.llm, app_config.agent
    with OpenAICompatibleClient(settings=settings) as client:
        agent = make_agent(
            llm=client,
            registry=ToolRegistry([tool]),
            session_manager=SessionManager(tmp_path),
            config=config,
        )
        result = agent.run(
            "请先调用一次 fake_logs，参数 service 为 payment。"
            "收到结果后直接回答，原样引用日志并简述支付服务遇到的问题。"
        )

    assert [call["service"] for call in tool.calls] == ["payment"]
    user, request, observation, _ = SessionManager(tmp_path).get_or_create().messages
    assert user.role == "user"
    (call,) = request.tool_calls
    assert call.name == "fake_logs"
    feedback = observation.tool_result
    assert feedback is not None and feedback.tool_call_id == call.tool_call_id
    assert feedback.status == "success" and feedback.result == log
    assert result.stop_reason == "final_answer"
    assert result.final_answer and log in result.final_answer
