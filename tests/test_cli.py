"""在隔离工作目录中验证 CLI 行为，禁止使用实际模型服务。"""

import subprocess
import sys
from collections.abc import Sequence
from functools import partial
from importlib.metadata import version
from pathlib import Path
from unittest.mock import MagicMock

import httpx
import pytest
from typer.testing import CliRunner

from microsre import cli
from microsre.agent.messages import Message, ToolCall
from microsre.agent.stats import TokenUsage
from microsre.cli import app
from microsre.llm.exceptions import LLMAuthenticationError, LLMError, LLMTimeoutError
from tests.fakes import FakeClock, FakeLLM


@pytest.fixture(autouse=True)
def isolate_cli(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """所有命令使用临时工作目录，意外发起 HTTP 请求时立即失败。"""
    monkeypatch.chdir(tmp_path)

    def block_network(*args: object) -> None:
        """防止测试因注入失效而访问真实模型。"""
        pytest.fail("CLI 离线测试尝试访问网络")

    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", block_network)


def use_model(monkeypatch: pytest.MonkeyPatch, model: FakeLLM) -> MagicMock:
    """注入离线模型并记录上下文管理器是否释放连接。"""
    client = MagicMock()
    client.__enter__.return_value = model
    monkeypatch.setattr(cli, "OpenAICompatibleClient", lambda: client)
    return client


def test_help_describes_project_and_version_option() -> None:
    """根帮助展示项目、版本选项和问答入口。"""
    result = CliRunner().invoke(app, ["--help"])

    assert result.exit_code == 0
    assert "MicroSRE" in result.output
    assert "故障诊断" in result.output
    assert "--version" in result.output
    assert "ask" in result.output


def test_no_arguments_shows_help() -> None:
    """没有参数时正常显示帮助，退出码为零。"""
    result = CliRunner().invoke(app, [])

    assert result.exit_code == 0
    assert "--help" in result.output
    assert "--version" in result.output


def test_version_matches_package_metadata() -> None:
    """版本号来自安装元数据。"""
    result = CliRunner().invoke(app, ["--version"])

    assert result.exit_code == 0
    assert result.output.strip() == f"MicroSRE {version('microsre')}"


def test_unknown_option_is_rejected() -> None:
    """不识别的命令行选项应报告用法错误。"""
    result = CliRunner().invoke(app, ["--unknown"])

    assert result.exit_code == 2
    assert "--unknown" in result.output


def test_module_entrypoint_reports_installed_version() -> None:
    """模块入口与 Typer 应用报告相同的版本。"""
    result = subprocess.run(
        [sys.executable, "-m", "microsre", "--version"],
        capture_output=True,
        text=True,
    )

    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == f"MicroSRE {version('microsre')}"


def test_help_and_version_never_create_client(monkeypatch: pytest.MonkeyPatch) -> None:
    """帮助和版本不加载模型配置，子命令帮助说明演示仍会调用真实模型。"""
    factory = MagicMock(side_effect=AssertionError("不应初始化客户端"))
    monkeypatch.setattr(cli, "OpenAICompatibleClient", factory)
    for args in ([], ["--version"], ["--help"], ["ask", "--help"]):
        result = CliRunner().invoke(app, args)
        assert result.exit_code == 0
    for option in ("--demo", "--verbose", "-v", "--max-steps", "真实模型"):
        assert option in result.output
    factory.assert_not_called()


@pytest.mark.parametrize(
    "args",
    [
        [],
        [""],
        [" \t "],
        ["问题", "--max-steps", "0"],
        ["问题", "--max-steps", "-1"],
        ["问题", "--max-steps", "1.5"],
        ["问题", "--max-steps", "abc"],
    ],
)
def test_invalid_ask_fails_before_opening_client(
    args: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """参数错误不会触发模型调用或读取凭据。"""
    factory = MagicMock(side_effect=AssertionError("不能调用模型"))
    monkeypatch.setattr(cli, "OpenAICompatibleClient", factory)
    result = CliRunner().invoke(app, ["ask", *args])
    assert result.exit_code == 2
    assert not result.stdout and result.stderr
    assert ("--max-steps" if "--max-steps" in args else "问题") in result.stderr
    factory.assert_not_called()


def test_ask_injects_prompt_without_tools(monkeypatch: pytest.MonkeyPatch) -> None:
    """普通问答只显示答案，不传入演示工具或额外调查记录。"""
    answer = "微服务可以按业务边界独立部署。"
    model = FakeLLM(Message(role="assistant", content=answer))
    client = use_model(monkeypatch, model)
    result = CliRunner().invoke(app, ["ask", "什么是微服务？"])
    assert result.exit_code == 0
    assert result.stdout.strip() == answer
    assert not result.stderr
    assert model.tools == [[]]
    system, user = model.histories[0]
    assert user == Message(role="user", content="什么是微服务？")
    assert system.role == "system" and system.content
    for term in ("故障诊断", "中文", "不可信", "候选根因", "支持证据", "待确认信息", "修复建议"):
        assert term in system.content
    client.__exit__.assert_called_once()


def test_demo_notice_is_independent_of_verbose(monkeypatch: pytest.MonkeyPatch) -> None:
    """模型直接回答时也提醒演示会调用真实模型，默认不输出执行统计。"""
    model = FakeLLM(Message(role="assistant", content="请补充异常发生时间。"))
    use_model(monkeypatch, model)
    result = CliRunner().invoke(app, ["ask", "排查订单服务异常", "--demo"])
    assert result.exit_code == 0
    assert result.stdout.strip() == "请补充异常发生时间。"
    assert "模拟数据" in result.stderr and "真实模型" in result.stderr
    assert "调用次数" not in result.output


def test_reasoning_alone_is_not_an_answer(monkeypatch: pytest.MonkeyPatch) -> None:
    """只包含模型内部分析的文本不能作为有效答复输出。"""
    model = FakeLLM(Message(role="assistant", content="<think>内部分析</think>"))
    use_model(monkeypatch, model)
    result = CliRunner().invoke(app, ["ask", "排查异常"])
    assert result.exit_code == 1 and not result.stdout
    assert "内部分析" not in result.output
    assert "响应无效" in result.stderr


def test_demo_follows_the_evidence_and_shows_only_safe_activity(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """从订单日志追查支付依赖，记录调用顺序、错误和统计，隐藏模型中间文本。"""
    first = Message(
        role="assistant",
        content="中间分析不可见",
        tool_calls=[
            ToolCall(tool_call_id="b", name="query_logs", arguments={"service": "order"}),
            ToolCall(
                tool_call_id="a",
                name="query_metrics",
                arguments={"service": "order", "token": "私密参数"},
            ),
        ],
    )

    def follow_order(history: Sequence[Message]) -> Message:
        """订单日志给出下游服务，非法字段由执行循环回填错误。"""
        order, invalid = history[-2].tool_result, history[-1].tool_result
        assert order and order.status == "success" and "payment" in str(order.result).lower()
        assert invalid and invalid.error_code == "invalid_arguments"
        return Message(
            role="assistant",
            tool_calls=[
                ToolCall(tool_call_id="a", name="query_logs", arguments={"service": "payment"}),
                ToolCall(
                    tool_call_id="c", name="get_service_status", arguments={"service": "redis"}
                ),
            ],
        )

    def diagnose(history: Sequence[Message]) -> Message:
        """只有查询到对应的支付日志和 Redis 探测状态才给出诊断。"""
        payment, redis = history[-2].tool_result, history[-1].tool_result
        assert payment and "Redis connection refused" in str(payment.result)
        assert redis and "unavailable" in str(redis.result)
        return Message(role="assistant", content="支付连接 Redis 被拒绝，订单请求受影响。")

    model = FakeLLM(first, follow_order, diagnose)
    use_model(monkeypatch, model)
    result = CliRunner().invoke(app, ["ask", "排查订单", "--demo", "-v"])
    assert result.exit_code == 0, result.exception
    assert result.stdout.strip() == "支付连接 Redis 被拒绝，订单请求受影响。"
    assert len(model.histories) == 3
    assert all(
        {t["name"] for t in tools} == {"query_logs", "query_metrics", "get_service_status"}
        for tools in model.tools
    )
    assert "模拟" in (model.histories[0][0].content or "")
    trace = result.stderr
    assert "模拟数据" in trace and "真实模型" in trace
    assert (
        trace.index("query_logs") < trace.index("query_metrics") < trace.index("get_service_status")
    )
    assert "service=payment" in trace
    assert "成功" in trace and "失败" in trace
    assert "模型调用次数 3" in trace and "工具调用次数 4" in trace
    assert "模型总请求次数 3" in trace and "重试次数 0" in trace
    assert "工具执行次数 3" in trace
    assert "输入 Token 未知" in trace and "输出 Token 未知" in trace and "总 Token 未知" in trace
    assert "总耗时" in trace and "停止原因" in trace and "final_answer" in trace
    for hidden in ("中间分析不可见", "私密参数", "Redis connection refused", "排查订单"):
        assert hidden not in result.output


@pytest.mark.parametrize(
    ("file_value", "options", "expected"),
    [
        (None, [], 10),
        ("2", [], 2),
        ("2", ["--max-steps", "3"], 3),
        ("bad", ["--max-steps", "1"], 1),
    ],
)
def test_max_steps_stops_without_exposing_partial_answer(
    file_value: str | None,
    options: list[str],
    expected: int,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """CLI 优先于文件和默认值，达到上限只输出未完成提示。"""
    monkeypatch.setenv("AGENT_MAX_STEPS", "99")
    if file_value is not None:
        (tmp_path / ".env").write_text(f"AGENT_MAX_STEPS={file_value}\n", encoding="utf-8")
    call = ToolCall(tool_call_id="r", name="get_service_status", arguments={"service": "redis"})
    request = Message(role="assistant", content="中间回答", tool_calls=[call])
    model = FakeLLM(*([request] * expected))
    client = use_model(monkeypatch, model)
    result = CliRunner().invoke(app, ["ask", "排查", "--demo", "--verbose", *options])
    assert result.exit_code == 3 and not result.stdout
    assert len(model.histories) == expected
    assert "调查未完成" in result.stderr and "max_steps" in result.stderr
    assert "最大轮数" in result.stderr
    assert "中间回答" not in result.output
    client.__exit__.assert_called_once()


def test_configuration_errors_are_safe(tmp_path: Path) -> None:
    """缺少模型配置和非法文件轮数都应提供中文配置提示，不回显原值。"""
    runner = CliRunner()
    missing = runner.invoke(app, ["ask", "问题"])
    assert missing.exit_code == 2 and not missing.stdout
    assert ".env" in missing.stderr and "LLM_API_KEY" in missing.stderr
    (tmp_path / ".env").write_text("AGENT_MAX_STEPS=secret-marker\n", encoding="utf-8")
    invalid = runner.invoke(app, ["ask", "问题"])
    assert invalid.exit_code == 2 and not invalid.stdout
    assert "AGENT_MAX_STEPS" in invalid.stderr and "secret-marker" not in invalid.output


@pytest.mark.parametrize(
    "key",
    [
        "AGENT_MAX_TOOL_CALLS",
        "AGENT_MAX_TOTAL_TOKENS",
        "AGENT_TIMEOUT_SECONDS",
        "TOOL_TIMEOUT_SECONDS",
        "LLM_MAX_RETRIES",
    ],
)
def test_invalid_limits_report_only_safe_setting_names(
    key: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """配置错误仅指出需要检查的字段，不回显原值或启动模型。"""
    (tmp_path / ".env").write_text(f"{key}=private-value\n", encoding="utf-8")
    factory = MagicMock(side_effect=AssertionError("不应初始化客户端"))
    monkeypatch.setattr(cli, "OpenAICompatibleClient", factory)
    result = CliRunner().invoke(app, ["ask", "排查"])
    assert result.exit_code == 2 and not result.stdout
    assert key in result.stderr and "private-value" not in result.stderr
    factory.assert_not_called()


def test_tool_limit_reports_the_actual_reason(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """工具次数先于轮数耗尽时，用户能看到对应的停止原因。"""
    (tmp_path / ".env").write_text("AGENT_MAX_TOOL_CALLS=1\n", encoding="utf-8")
    call = ToolCall(tool_call_id="r", name="get_service_status", arguments={"service": "redis"})
    use_model(monkeypatch, FakeLLM(Message(role="assistant", tool_calls=[call])))
    result = CliRunner().invoke(app, ["ask", "排查", "--demo", "-v"])
    assert result.exit_code == 3 and not result.stdout
    assert "调查未完成" in result.stderr and "工具调用次数上限" in result.stderr
    assert "停止原因 max_tool_calls" in result.stderr and "最大轮数" not in result.stderr


def test_token_limit_reports_usage_and_no_partial_answer(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """回复请求工具且已用完 Token 时，输出实际用量并提示预算耗尽。"""
    (tmp_path / ".env").write_text("AGENT_MAX_TOTAL_TOKENS=50\n", encoding="utf-8")
    message = Message(
        role="assistant",
        content="中间回答",
        tool_calls=[ToolCall(tool_call_id="r", name="query_logs", arguments={"service": "order"})],
        usage=TokenUsage(prompt_tokens=37, completion_tokens=13, total_tokens=50),
    )
    use_model(monkeypatch, FakeLLM(message))
    result = CliRunner().invoke(app, ["ask", "排查", "--demo", "-v"])
    assert result.exit_code == 3 and not result.stdout
    assert "调查未完成" in result.stderr and "Token 用量上限" in result.stderr
    assert "停止原因 max_tokens" in result.stderr and "中间回答" not in result.stderr
    assert "输入 Token 37" in result.stderr and "输出 Token 13" in result.stderr
    assert "总 Token 50" in result.stderr and "不完整" not in result.stderr


def test_late_answer_is_hidden_and_timeout_uses_loop_clock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """模拟到达调查截止时间，详细输出使用调查内部时钟的实际耗时。"""
    (tmp_path / ".env").write_text("AGENT_TIMEOUT_SECONDS=3\n", encoding="utf-8")
    clock = FakeClock()

    def late_answer(history: Sequence[Message]) -> Message:
        """推进模拟时钟，无需等待。"""
        clock.sleep(3)
        return Message(role="assistant", content="迟到的回答")

    monkeypatch.setattr(cli, "AgentLoop", partial(cli.AgentLoop, clock=clock, sleep=clock.sleep))
    use_model(monkeypatch, FakeLLM(late_answer))
    result = CliRunner().invoke(app, ["ask", "排查", "-v"])
    assert result.exit_code == 3 and not result.stdout
    assert "调查超时" in result.stderr and "调查未完成" in result.stderr
    assert "停止原因 timeout" in result.stderr and "总耗时 3.00 秒" in result.stderr
    assert "迟到的回答" not in result.stderr


def test_retry_counts_requests_separately_from_rounds(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """重试增加请求数，不额外消耗模型轮数。"""
    (tmp_path / ".env").write_text("LLM_MAX_RETRIES=1\n", encoding="utf-8")
    clock = FakeClock()
    monkeypatch.setattr(cli, "AgentLoop", partial(cli.AgentLoop, clock=clock, sleep=clock.sleep))
    model = FakeLLM(LLMTimeoutError("私密信息"), Message(role="assistant", content="回答"))
    use_model(monkeypatch, model)
    result = CliRunner().invoke(app, ["ask", "问题", "--max-steps", "1", "-v"])
    assert result.exit_code == 0 and result.stdout.strip() == "回答"
    assert "模型调用次数 1 轮" in result.stderr and "模型总请求次数 2" in result.stderr
    assert "重试次数 1" in result.stderr and "私密信息" not in result.stderr


@pytest.mark.parametrize(
    ("error", "code", "notice"),
    [
        (LLMAuthenticationError("私密信息"), 1, "认证"),
        (LLMTimeoutError("私密信息"), 1, "超时"),
        (LLMError("私密信息"), 1, "模型"),
        (KeyboardInterrupt(), 130, "中断"),
    ],
)
def test_ask_errors_release_client_and_hide_details(
    error: BaseException, code: int, notice: str, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """错误和用户中断均释放连接，不回显异常原文或调查历史。"""
    (tmp_path / ".env").write_text("LLM_MAX_RETRIES=0\n", encoding="utf-8")

    def fail(history: Sequence[Message]) -> Message:
        """模拟模型请求过程中失败。"""
        raise error

    client = use_model(monkeypatch, FakeLLM(fail))
    result = CliRunner().invoke(app, ["ask", "敏感问题", "--verbose"])
    assert result.exit_code == code
    assert not result.stdout and notice in result.stderr
    assert "私密信息" not in result.output and "敏感问题" not in result.output
    client.__exit__.assert_called_once()
