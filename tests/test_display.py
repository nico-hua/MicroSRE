"""验证调查记录按调用标识配对，并限制终端可见内容。"""

import pytest

from microsre.agent.messages import AgentResult, Message, ToolCall, ToolResult
from microsre.agent.stats import ContextRound, ExecutionStats, TokenUsage
from microsre.cli.display import format_answer, format_model_error, show_trace
from microsre.llm.exceptions import (
    ContextWindowExceededError,
    LLMConfigurationError,
    LLMConnectionError,
)


def test_model_errors_only_display_known_configuration_keys() -> None:
    """配置错误仅显示已知字段名，其他错误只显示预设提示。"""
    detail = "LLM_MODEL=private-marker"
    config_error = format_model_error(LLMConfigurationError(detail))
    assert "LLM_MODEL" in config_error and "private-marker" not in config_error
    connection_error = format_model_error(LLMConnectionError(detail))
    assert "连接" in connection_error and "private-marker" not in connection_error
    context_error = format_model_error(ContextWindowExceededError(detail))
    assert "上下文" in context_error and "private-marker" not in context_error


def test_trace_pairs_by_id_within_each_round(capsys: pytest.CaptureFixture[str]) -> None:
    """同轮结果乱序且跨轮复用标识时，仍按请求顺序展示各自的状态。"""
    call = ToolCall(
        tool_call_id="reused", name="fake_logs", arguments={"service": "order", "limit": 3}
    )
    other = ToolCall(
        tool_call_id="second",
        name="list_metrics",
        arguments={"prefix": "private-marker", "limit": 5},
    )
    failed = ToolResult(
        tool_call_id="reused", status="error", error_code="execution_error", error="异常原文"
    )
    result = AgentResult(
        final_answer="结论",
        messages=[
            Message(role="assistant", tool_calls=[call, other]),
            Message(
                role="tool",
                tool_result=ToolResult(
                    tool_call_id="second",
                    status="success",
                    evidence_id="E001",
                    result={"evidence_id": "E999"},
                ),
            ),
            Message(role="tool", tool_result=failed),
            Message(role="assistant", tool_calls=[call]),
            Message(role="tool", tool_result=ToolResult(tool_call_id="reused", status="success")),
            Message(role="assistant", content="结论"),
        ],
        model_call_count=3,
        tool_call_count=3,
        stop_reason="final_answer",
        stats=ExecutionStats(
            model_call_count=3,
            model_request_count=3,
            tool_call_count=3,
            tool_execution_count=3,
            elapsed_seconds=1.25,
        ),
    )
    show_trace(result, {"fake_logs", "list_metrics"}, evidence_enabled=True)
    trace = capsys.readouterr().err
    assert "1.25" in trace and "异常原文" not in trace and "结论" not in trace
    assert "limit=3" in trace and "limit=5" in trace
    assert "private-marker" not in trace and "service=" not in trace and "其余已隐藏" in trace
    first, second, third = [
        line for line in trace.splitlines() if "fake_logs" in line or "list_metrics" in line
    ]
    assert "fake_logs" in first and "失败" in first
    assert "list_metrics" in second and "成功" in second
    assert "E001" in second and "E999" not in trace
    assert "fake_logs" in third and "成功" in third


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
        stats=ExecutionStats(model_call_count=1, model_request_count=1, tool_call_count=1),
    )
    show_trace(result, {"fake_logs"})
    trace = capsys.readouterr().err
    assert "secret" not in trace and "未知工具" in trace


@pytest.mark.parametrize(("total", "expected"), [(None, "总 Token 未知"), (8, "总 Token 8")])
def test_trace_distinguishes_unreported_usage_from_zero(
    total: int | None, expected: str, capsys: pytest.CaptureFixture[str]
) -> None:
    """部分轮次缺失用量时保留已报告的零值，不能自行推算未返回的总量。"""
    stats = ExecutionStats(
        model_call_count=2,
        model_request_count=2,
        usage=TokenUsage(prompt_tokens=8, completion_tokens=0, total_tokens=total),
        usage_complete=False,
    )
    result = AgentResult(
        final_answer="诊断结果",
        messages=[],
        model_call_count=2,
        tool_call_count=0,
        stop_reason="final_answer",
        stats=stats,
    )
    show_trace(result, set())
    trace = capsys.readouterr().err
    assert "输入 Token 8" in trace and "输出 Token 0" in trace
    assert expected in trace and "不完整" in trace


def test_trace_distinguishes_compression_estimates_from_usage(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """压缩汇总以累计输入作分母，服务端用量独立展示。"""
    stats = ExecutionStats(
        compression_enabled=True,
        context_rounds=[
            ContextRound(round_number=1, message_count=1, tool_count=2, user_tokens=20),
            ContextRound(
                round_number=2,
                message_count=3,
                tool_count=2,
                user_tokens=20,
                tool_result_tokens_by_name={"list_metrics": 30},
                compressed_result_count=1,
                saved_tokens=30,
            ),
        ],
        usage=TokenUsage(prompt_tokens=65, completion_tokens=8, total_tokens=73),
    )
    result = AgentResult(
        final_answer="完成",
        messages=[],
        model_call_count=2,
        tool_call_count=1,
        stop_reason="final_answer",
        stats=stats,
    )
    show_trace(result, {"list_metrics"}, evidence_enabled=True)
    trace = capsys.readouterr().err
    assert "工具结果压缩（本地估算）" in trace and "按轮累计展示 1 次" in trace
    assert "压缩前 100" in trace and "压缩后 70" in trace
    assert "节省 30 Token（30.0%）" in trace
    assert "输入 Token 65" in trace and "总 Token 73" in trace
    assert "历史压缩" not in trace and "摘要模型" not in trace


def test_trace_separates_summary_overhead_from_main_model(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """逐轮摘要占用是估算值，生成摘要的实际消耗单列，并计入调查总用量。"""
    stats = ExecutionStats(history_compaction_count=1)
    stats.record_summary(attempts=2, usage=TokenUsage(prompt_tokens=32, completion_tokens=0))
    stats.record_round(
        ContextRound(
            round_number=1, message_count=3, tool_count=0, user_tokens=5, summary_tokens=17
        ),
        attempts=1,
        usage=TokenUsage(prompt_tokens=24, completion_tokens=8, total_tokens=32),
    )
    result = AgentResult(
        final_answer="完成",
        messages=[],
        model_call_count=1,
        tool_call_count=0,
        stop_reason="final_answer",
        stats=stats,
    )
    show_trace(result, set())
    trace = " ".join(capsys.readouterr().err.split())
    assert "摘要 工具定义" in trace and "17 0 0 22 24" in trace
    assert "历史压缩 1 次" in trace and "主模型总请求次数 1" in trace
    assert "摘要模型请求次数 2" in trace and "摘要重试次数 1" in trace
    assert "摘要额外用量（服务端，缺报） 输入 Token 32 输出 Token 0 总 Token 未知" in trace
    assert "调查总用量（含摘要） 输入 Token 56 输出 Token 8 总 Token 32" in trace
    assert "Token 用量不完整" in trace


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
