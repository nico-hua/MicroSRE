"""离线核对消息和工具定义的本地 Token 估算。"""

import math

import pytest

from microsre.agent.messages import Message, ToolCall
from microsre.config import AgentConfig
from microsre.context.tokens import HeuristicTokenEstimator
from microsre.tools.builtin.read_evidence import ReadEvidence
from microsre.tools.registry import ToolRegistry
from tests.fakes import FakeLLM, FakeTool, make_agent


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


@pytest.mark.parametrize("invalid", [None, -1, True])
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
    result = make_agent(
        model,
        registry=ToolRegistry([ReadEvidence()]),
        token_estimator=BrokenEstimator(),
        config=AgentConfig(),
    ).run("private-question")
    assert result.final_answer == "已完成"
    assert len(model.histories) == 1
    assert "默认估算" in caplog.text and "private" not in caplog.text


def test_protocol_estimate_does_not_reject_a_custom_client_history() -> None:
    """自定义模型仍能看到参数错误，估算不能提前抛出适配层的编码异常。"""
    call = ToolCall(tool_call_id="x", name="fake_logs", arguments={"service": math.nan})
    estimator = RecordingEstimator()
    model = FakeLLM(
        Message(
            role="assistant",
            tool_calls=[call],
        ),
        Message(role="assistant", content="参数有误"),
    )
    result = make_agent(
        model,
        registry=ToolRegistry([FakeTool({}), ReadEvidence()]),
        token_estimator=estimator,
        config=AgentConfig(),
    ).run("检查")
    assert result.stop_reason == "final_answer"
    assert model.histories[1][-1].tool_result.error_code == "invalid_arguments"
    assert math.isnan(model.histories[1][-2].tool_calls[0].arguments["service"])
    assert "usage" not in estimator.parts[-2]
