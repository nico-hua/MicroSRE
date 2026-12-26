"""验证调查记录按调用标识配对，并限制终端可见内容。"""

import pytest

from microsre.agent.messages import AgentResult, Message, ToolCall, ToolResult
from microsre.display import format_answer, show_trace


def test_trace_pairs_by_id_within_each_round(capsys: pytest.CaptureFixture[str]) -> None:
    """同轮结果乱序且跨轮复用标识时，仍按请求顺序展示各自的状态。"""
    call = ToolCall(
        tool_call_id="reused", name="query_logs", arguments={"service": "order", "limit": 3}
    )
    other = ToolCall(
        tool_call_id="second",
        name="query_metrics",
        arguments={"service": "payment", "window_minutes": 5},
    )
    failed = ToolResult(
        tool_call_id="reused", status="error", error_code="execution_error", error="异常原文"
    )
    result = AgentResult(
        final_answer="结论",
        messages=[
            Message(role="assistant", tool_calls=[call, other]),
            Message(role="tool", tool_result=ToolResult(tool_call_id="second", status="success")),
            Message(role="tool", tool_result=failed),
            Message(role="assistant", tool_calls=[call]),
            Message(role="tool", tool_result=ToolResult(tool_call_id="reused", status="success")),
            Message(role="assistant", content="结论"),
        ],
        model_call_count=3,
        tool_call_count=3,
        stop_reason="final_answer",
    )
    show_trace(result, 1.25, {"query_logs", "query_metrics"})
    trace = capsys.readouterr().err
    assert "1.25" in trace and "异常原文" not in trace and "结论" not in trace
    assert "limit=3" in trace and "window_minutes=5" in trace
    first, second, third = [line for line in trace.splitlines() if "query_" in line]
    assert "query_logs" in first and "失败" in first
    assert "query_metrics" in second and "成功" in second
    assert "query_logs" in third and "成功" in third


def test_trace_omits_arbitrary_model_input(capsys: pytest.CaptureFixture[str]) -> None:
    """畸形参数、未注册的工具名及原始调用 ID 都不能成为泄密通道。"""
    call = ToolCall(
        tool_call_id="secret-id",
        name="secret-name",
        arguments={"service": "secret-service", "limit": {"token": "secret-key"}},
    )
    result = AgentResult(
        final_answer=None,
        messages=[Message(role="assistant", tool_calls=[call])],
        model_call_count=1,
        tool_call_count=1,
        stop_reason="max_steps",
    )
    show_trace(result, 0, {"query_logs"})
    trace = capsys.readouterr().err
    assert "secret" not in trace and "未知工具" in trace


def test_answer_excludes_reasoning_credentials_and_terminal_controls() -> None:
    """模型的可见文本也可能夹带思考标签、凭据或终端控制字符。"""
    text = "<think>内部思考\n不能公开</think>\n支付异常。\x1b[31m\nLLM_API_KEY=private-marker"
    answer = format_answer(text)
    assert "支付异常。" in answer
    assert "思考" not in answer and "private-marker" not in answer and "\x1b" not in answer
    assert format_answer("结论。<think>未闭合的分析") == "结论。"


@pytest.mark.parametrize(
    "fragment",
    [
        'LLM_API_KEY="value with private-marker"',
        '{"api_key": "private-marker"}',
        "Authorization: Bearer private-marker",
        "API key: private-marker",
        "token='private-marker'",
        "sk-test-private-marker",
    ],
)
def test_answer_masks_common_credentials(fragment: str) -> None:
    """常见的赋值、JSON 及认证头写法均不应回显凭据。"""
    answer = format_answer(f"配置片段\n{fragment}\n请检查。")
    assert "private-marker" not in answer
    assert answer.startswith("配置片段") and answer.endswith("请检查。")
