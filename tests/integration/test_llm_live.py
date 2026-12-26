"""需要显式启用并配置服务的真实模型集成测试。"""

import pytest

from microsre.agent.loop import AgentLoop
from microsre.llm.openai_compatible import OpenAICompatibleClient


def test_live_text_answer(pytestconfig: pytest.Config) -> None:
    """手动验证真实服务能通过 AgentLoop 返回纯文本。"""
    if not pytestconfig.getoption("--run-llm-live"):
        pytest.skip("未启用 --run-llm-live")

    with OpenAICompatibleClient() as client:
        result = AgentLoop(llm=client).run("请用一句话介绍微服务架构。")

    assert result.stop_reason == "final_answer"
    assert result.final_answer and result.final_answer.strip()
    assert (result.model_call_count, result.tool_call_count) == (1, 0)
