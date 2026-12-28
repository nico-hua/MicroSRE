"""在隔离工作目录中验证 CLI 行为，禁止使用实际模型服务。"""

import subprocess
import sys
from collections.abc import Sequence
from contextlib import nullcontext
from functools import partial
from importlib import import_module
from importlib.metadata import distribution, version
from pathlib import Path
from unittest.mock import MagicMock

import httpx
import pytest
from typer.testing import CliRunner

from microsre.agent.messages import Message, ToolCall
from microsre.agent.stats import TokenUsage
from microsre.cli import app
from microsre.config import AgentConfig, LLMSettings
from microsre.context.budget import ContextBudget
from microsre.context.manager import ContextManager
from microsre.llm.exceptions import LLMAuthenticationError, LLMError, LLMTimeoutError
from microsre.tools.builtin.current_time import GetCurrentTime
from microsre.tools.registry import ToolRegistry
from tests.fakes import BUILTIN_NAMES, FakeClock, FakeLLM, FakeTool

# 包级 app 是 Typer 应用，替换依赖时必须定位到定义命令的模块。
cli = import_module("microsre.cli.app")
PROMETHEUS = '[prometheus]\nenabled = true\nurl = "https://offline.invalid"'


def write_model_config(tmp_path: Path, extra: str = "") -> None:
    """仅在当前测试的临时目录放置离线模型配置。"""
    (tmp_path / ".env").write_text(
        "LLM_API_KEY=offline-only-marker\n"
        "LLM_BASE_URL=https://example.invalid/v1\n"
        "LLM_MODEL=test-model\n" + extra,
        encoding="utf-8",
    )


@pytest.fixture(autouse=True)
def isolate_cli(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """所有命令使用临时工作目录，意外发起 HTTP 请求时立即失败。"""
    monkeypatch.chdir(tmp_path)
    write_model_config(tmp_path)

    def block_network(*args: object) -> None:
        """防止测试因注入失效而访问真实模型。"""
        pytest.fail("CLI 离线测试尝试访问网络")

    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", block_network)


@pytest.fixture(autouse=True)
def clock(monkeypatch: pytest.MonkeyPatch) -> FakeClock:
    """所有 CLI 用例都用可控时钟，防止错误路径意外进入真实等待。"""
    timer = FakeClock()
    monkeypatch.setattr("microsre.agent.loop.monotonic", timer)
    return timer


def use_model(monkeypatch: pytest.MonkeyPatch, model: FakeLLM) -> MagicMock:
    """注入离线模型并记录上下文管理器是否释放连接。"""
    client = MagicMock()

    def offline_client(*, settings: LLMSettings) -> MagicMock:
        """同真实客户端一样从传入配置取得重试次数。"""
        client.__enter__.return_value = model.with_retry_options(max_retries=settings.max_retries)
        return client

    monkeypatch.setattr(cli, "OpenAICompatibleClient", offline_client)
    return client


def test_help_describes_project_and_version_option() -> None:
    """根帮助展示项目、版本选项和问答入口。"""
    result = CliRunner().invoke(app, ["--help"])

    assert result.exit_code == 0
    assert "MicroSRE" in result.output
    assert "故障诊断" in result.output
    assert "--version" in result.output
    assert "ask" in result.output
    assert "tools" in result.output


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


def test_cli_package_exports_the_typer_application() -> None:
    """控制台入口通过包级 app 访问定义在子模块中的同一个 Typer 应用。"""
    scripts = distribution("microsre").entry_points.select(group="console_scripts", name="microsre")
    (entrypoint,) = scripts
    assert entrypoint.load() is app is cli.app


def test_namespace_and_module_entrypoint() -> None:
    """根包无需初始化文件，模块入口复用控制台应用，导入时不启动命令。"""
    spec = import_module("microsre").__spec__
    assert spec is not None and spec.origin is None
    assert import_module("microsre.__main__").app is app


def test_help_and_version_never_create_client(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """帮助和版本不加载模型配置，工具配置损坏时仍可使用。"""
    (tmp_path / "tools.toml").write_text("[tools", encoding="utf-8")
    factory = MagicMock(side_effect=AssertionError("不应初始化客户端"))
    loader = MagicMock(side_effect=AssertionError("不应加载模型配置"))
    monkeypatch.setattr(cli, "load_run_settings", loader)
    monkeypatch.setattr(cli, "OpenAICompatibleClient", factory)
    for args in ([], ["--version"], ["--help"], ["tools", "list", "--help"], ["ask", "--help"]):
        result = CliRunner().invoke(app, args)
        assert result.exit_code == 0
    for option in ("--verbose", "-v", "--max-steps"):
        assert option in result.output
    factory.assert_not_called()
    loader.assert_not_called()


@pytest.mark.parametrize(
    ("config", "names"),
    [
        (None, BUILTIN_NAMES),
        ('[tools]\nbuiltin = ["read_evidence", "ask_user"]', ["read_evidence", "ask_user"]),
        ('[tools]\nbuiltin = ["get_current_time"]', ["get_current_time"]),
        ('[tools]\nbuiltin = ["reply_to_user", "ask_user"]', ["reply_to_user", "ask_user"]),
        (PROMETHEUS, [*BUILTIN_NAMES, "list_metrics", "query_prometheus"]),
        ("[tools]\nbuiltin=[]\n" + PROMETHEUS, ["list_metrics", "query_prometheus"]),
        ("[tools]\nbuiltin = []", []),
    ],
)
def test_tools_list_respects_config_without_model(
    config: str | None, names: list[str], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """列出工具时无需模型配置，按注册顺序展示名称和说明。"""
    directory = tmp_path / "without-model"
    directory.mkdir()
    monkeypatch.chdir(directory)
    if config is not None:
        (directory / "tools.toml").write_text(config, encoding="utf-8")
    factory = MagicMock(side_effect=AssertionError("列出工具无需创建模型客户端"))
    monkeypatch.setattr(cli, "OpenAICompatibleClient", factory)
    reader = MagicMock(side_effect=AssertionError("列出工具不应读取 .env"))
    monkeypatch.setattr("microsre.config.loader.dotenv_values", reader)
    result = CliRunner().invoke(app, ["tools", "list"])

    assert result.exit_code == 0, result.output
    factory.assert_not_called()
    reader.assert_not_called()
    if not names:
        assert result.stdout.strip() == "未启用任何工具。"
        return
    lines = result.stdout.splitlines()
    assert [line.split()[0] for line in lines] == names
    # PromQL 工具也可能说明 UTC 时间，按工具分别核对描述。
    descriptions = dict(line.split(maxsplit=1) for line in lines)
    keywords = {
        "get_current_time": "UTC",
        "submit_report": "报告",
        "ask_user": "选项",
        "reply_to_user": "回答",
        "read_evidence": "快照",
        "list_metrics": "Prometheus",
        "query_prometheus": "PromQL",
    }
    for name in names:
        assert keywords[name] in descriptions[name]


@pytest.mark.parametrize("args", [["ask", "支付异常"], ["tools", "list"]])
def test_invalid_tools_config_fails_before_dotenv(
    args: list[str], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """工具配置无效时，两条命令都应先提示文件名，不读取凭据。"""
    (tmp_path / "tools.toml").write_text('[tools]\nbuiltin = ["unknown_tool"]', encoding="utf-8")
    reader = MagicMock(side_effect=AssertionError("不应读取 .env"))
    monkeypatch.setattr("microsre.config.loader.dotenv_values", reader)
    result = CliRunner().invoke(app, args)

    assert result.exit_code == 2 and not result.stdout
    assert "tools.toml" in result.stderr
    reader.assert_not_called()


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


def test_ask_injects_prompt_without_builtin_tools(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """显式关闭内置工具后仍传入系统提示，默认只显示答案。"""
    (tmp_path / "tools.toml").write_text("[tools]\nbuiltin = []", encoding="utf-8")
    answer = "微服务可以按业务边界独立部署。"
    model = FakeLLM(Message(role="assistant", content=answer))
    client = use_model(monkeypatch, model)
    result = CliRunner().invoke(app, ["ask", "什么是微服务？"])
    assert result.exit_code == 0
    assert result.stdout.strip() == answer
    assert not result.stderr
    assert model.tools[0] == []
    system, user = model.histories[0]
    assert user == Message(role="user", content="什么是微服务？")
    assert system.role == "system" and system.content
    assert "read_evidence" in system.content
    for term in ("故障诊断", "中文", "不可信", "候选根因", "支持证据", "待确认信息", "修复建议"):
        assert term in system.content
    client.__exit__.assert_called_once()


def test_ask_reloads_tools_and_preserves_history(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """同进程修改配置后再次提问，重新加载工具，同时保留原有交互。"""
    request = Message(
        role="assistant",
        tool_calls=[ToolCall(tool_call_id="probe", name="get_current_time")],
    )
    model = FakeLLM(
        request,
        Message(role="assistant", content="已查询系统时间。"),
        Message(role="assistant", content="这是普通回答。"),
    )
    use_model(monkeypatch, model)
    runner = CliRunner()
    investigation = runner.invoke(app, ["ask", "查询时间"])
    assert investigation.exit_code == 0 and investigation.stdout.strip() == "已查询系统时间。"
    assert [item["name"] for item in model.tools[0]] == BUILTIN_NAMES
    assert model.tools[1] == model.tools[0]
    result = model.histories[1][-1].tool_result
    assert result and result.tool_call_id == "probe" and result.status == "success"

    (tmp_path / "tools.toml").write_text("[tools]\nbuiltin = []", encoding="utf-8")
    plain = runner.invoke(app, ["ask", "什么是微服务？"])
    assert plain.exit_code == 0 and plain.stdout.strip() == "这是普通回答。"
    assert not plain.stderr and model.tools[2] == []
    system, *history, user = model.histories[2]
    assert history == [
        *model.histories[1][1:],
        Message(role="assistant", content="已查询系统时间。"),
    ]
    assert system.content == model.histories[0][0].content
    assert "只调用本轮实际提供的工具" in system.content
    assert system.role == "system" and system.content
    assert user == Message(role="user", content="什么是微服务？")


def test_ask_uses_selected_tools_in_order(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """按来源顺序加载工具，当前时间来自系统时钟，默认不输出执行统计。"""
    (tmp_path / "tools.toml").write_text(
        '[tools]\nbuiltin = ["get_current_time"]\n' + PROMETHEUS, encoding="utf-8"
    )
    call = ToolCall(tool_call_id="now", name="get_current_time")
    model = FakeLLM(
        Message(role="assistant", tool_calls=[call]),
        Message(role="assistant", content="已获取当前时间。"),
    )
    use_model(monkeypatch, model)
    result = CliRunner().invoke(app, ["ask", "现在几点？"])
    assert result.exit_code == 0
    assert result.stdout.strip() == "已获取当前时间。"
    assert [tool["name"] for tool in model.tools[0]] == [
        "get_current_time",
        "list_metrics",
        "query_prometheus",
    ]
    feedback = model.histories[1][-1].tool_result
    assert feedback and feedback.status == "success" and feedback.tool_call_id == "now"
    assert isinstance(feedback.result, dict) and feedback.result["source"] == "system_clock"
    assert feedback.result["iso8601"] and "unix_timestamp" in feedback.result
    assert "调用次数" not in result.output
    assert not result.stderr


def test_reasoning_alone_is_not_an_answer(monkeypatch: pytest.MonkeyPatch) -> None:
    """只包含模型内部分析的文本不能作为有效答复输出。"""
    model = FakeLLM(Message(role="assistant", content="<think>内部分析</think>"))
    use_model(monkeypatch, model)
    result = CliRunner().invoke(app, ["ask", "排查异常"])
    assert result.exit_code == 1 and not result.stdout
    assert "内部分析" not in result.output
    assert "响应无效" in result.stderr


@pytest.mark.parametrize("verbose", [False, True])
def test_ask_reads_evidence_without_printing_snapshots(
    verbose: bool, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """详细模式显示来源与回读编号，隐藏正文和非法编号。"""
    (tmp_path / "tools.toml").write_text("[tools]\n" + PROMETHEUS, encoding="utf-8")
    query = MagicMock(return_value=["private_metric"])
    monkeypatch.setattr("microsre.tools.prometheus.client.PrometheusClient.list_metrics", query)

    def read(history: Sequence[Message]) -> Message:
        """使用实际回填的编号，再请求一个非法编号，验证错误不会泄露参数。"""
        feedback = history[-1].tool_result
        assert feedback and feedback.evidence_id == "E001"
        return Message(
            role="assistant",
            tool_calls=[
                ToolCall(tool_call_id=str(i), name="read_evidence", arguments={"evidence_id": eid})
                for i, eid in enumerate((feedback.evidence_id, "private_id"))
            ],
        )

    model = FakeLLM(
        Message(role="assistant", tool_calls=[ToolCall(tool_call_id="1", name="list_metrics")]),
        read,
        Message(role="assistant", content="已核对。"),
    )
    use_model(monkeypatch, model)
    result = CliRunner().invoke(app, ["ask", "核对指标", *(["-v"] if verbose else [])])

    assert result.exit_code == 0, result.exception
    assert result.stdout.strip() == "已核对。"
    query.assert_called_once()
    prompt = model.histories[0][0].content
    assert prompt and "read_evidence" in prompt and "evidence_id" in prompt
    assert "private" not in result.output
    if not verbose:
        assert not result.stderr
        return
    calls, _, context = result.stderr.partition("逐轮上下文")
    rows = [line for line in calls.splitlines() if "成功" in line]
    assert len(rows) == 2
    assert "list_metrics" in rows[0] and "read_evidence" in rows[1]
    assert all("E001" in row for row in rows)
    assert "invalid_arguments" in calls
    assert "read_evidence" in context and "未知工具" not in result.stderr


@pytest.mark.parametrize(
    ("threshold", "verbose", "compressed", "reader"),
    [
        (None, True, True, True),
        (1, False, True, True),
        (16_384, True, False, True),
        (1, True, False, False),
    ],
)
def test_compression_requires_threshold_and_reader(
    threshold: int | None,
    verbose: bool,
    compressed: bool,
    reader: bool,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """仅在工具清单支持回读时精简超阈值的结果，未启用回读时仍保存证据。"""
    if threshold is not None:
        write_model_config(tmp_path, f"LLM_TOOL_RESULT_COMPRESSION_THRESHOLD_TOKENS={threshold}\n")
    selection = "" if reader else "[tools]\nbuiltin=[]\n"
    (tmp_path / "tools.toml").write_text(selection + PROMETHEUS, encoding="utf-8")
    metrics = [f"private_metric_{i}_" + "x" * 220 for i in range(40)]
    query = MagicMock(return_value=metrics)
    monkeypatch.setattr("microsre.tools.prometheus.client.PrometheusClient.list_metrics", query)
    model = FakeLLM(
        Message(role="assistant", tool_calls=[ToolCall(tool_call_id="a", name="list_metrics")]),
        Message(role="assistant", content="完成"),
    )
    use_model(monkeypatch, model)
    result = CliRunner().invoke(app, ["ask", "查询指标", *(["-v"] if verbose else [])])
    assert result.exit_code == 0, result.exception
    query.assert_called_once()
    assert result.stdout.strip() == "完成" and "private_metric" not in result.output
    prompt = model.histories[0][0].content
    feedback = model.histories[1][-1].tool_result
    assert prompt and feedback and isinstance(feedback.result, dict)
    assert "compressed=true" in prompt and "offset" in prompt and "未展示" in prompt
    assert "read_evidence" in prompt and feedback.evidence_id == "E001"
    assert ("read_evidence" in {tool["name"] for tool in model.tools[0]}) is reader
    assert feedback.result.get("compressed", False) is compressed
    if not compressed:
        assert feedback.result["metrics"] == metrics
    assert ("工具结果压缩（本地估算）" in result.stderr) == verbose
    if not verbose:
        assert not result.stderr


def test_ask_follows_the_evidence_and_shows_only_safe_activity(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """从订单日志追查支付依赖，记录调用顺序、错误和统计，隐藏模型中间文本。"""
    logs = FakeTool({"order": "payment failed", "payment": "Redis connection refused"})
    probe = FakeTool({"redis": "unavailable"}, name="fake_probe")
    registry = ToolRegistry([logs, GetCurrentTime(), probe])
    monkeypatch.setattr(cli, "load_tool_registry", lambda: nullcontext(registry))
    first = Message(
        role="assistant",
        content="中间分析不可见",
        tool_calls=[
            ToolCall(tool_call_id="b", name="fake_logs", arguments={"service": "order"}),
            ToolCall(
                tool_call_id="a",
                name="get_current_time",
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
                ToolCall(
                    tool_call_id="a", name="fake_logs", arguments={"service": "payment", "limit": 3}
                ),
                ToolCall(tool_call_id="c", name="fake_probe", arguments={"service": "redis"}),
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
    result = CliRunner().invoke(app, ["ask", "排查订单", "-v"])
    assert result.exit_code == 0, result.exception
    assert result.stdout.strip() == "支付连接 Redis 被拒绝，订单请求受影响。"
    assert len(model.histories) == 3
    assert all([t["name"] for t in tools] == registry.list_names() for tools in model.tools)
    prompt = model.histories[0][0].content
    assert prompt and "source" in prompt and "不可信" in prompt
    assert "Prometheus" in prompt and "指标名称" in prompt and "当前值" in prompt
    trace = result.stderr
    assert trace.index("fake_logs") < trace.index("get_current_time") < trace.index("fake_probe")
    assert "limit=3" in trace and "service=" not in trace and "其余已隐藏" in trace
    assert "成功" in trace and "失败" in trace
    assert "模型调用次数 3" in trace and "工具调用次数 4" in trace
    assert "模型总请求次数 3" in trace and "重试次数 0" in trace
    assert "工具执行次数 3" in trace
    assert "输入 Token 未知" in trace and "输出 Token 未知" in trace and "总 Token 未知" in trace
    assert "实际输入峰值 未知" in trace
    assert "总耗时" in trace and "停止原因" in trace and "final_answer" in trace
    for hidden in ("中间分析不可见", "私密参数", "Redis connection refused", "排查订单"):
        assert hidden not in result.output


def test_verbose_context_distinguishes_estimates_and_reported_zero(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """按轮展示输入构成，合并未注册工具的统计，不回显原始名称或消息。"""
    registry = ToolRegistry([FakeTool({"私密参数": "私密结果"})])
    monkeypatch.setattr(cli, "load_tool_registry", lambda: nullcontext(registry))
    calls = [
        ToolCall(tool_call_id="私密标识", name="fake_logs", arguments={"service": "私密参数"}),
        ToolCall(tool_call_id="b", name="私密名称一"),
        ToolCall(tool_call_id="c", name="私密名称二"),
    ]
    model = FakeLLM(
        Message(role="assistant", content="私密分析", tool_calls=calls),
        Message(role="assistant", content="结论", usage=TokenUsage(prompt_tokens=0)),
    )
    use_model(monkeypatch, model)
    result = CliRunner().invoke(app, ["ask", "私密问题", "--verbose"])

    assert result.exit_code == 0, result.exception
    assert result.stdout.strip() == "结论"
    assert "私密" not in result.output and "不可信" not in result.output
    assert "可用输入预算 131072 Token" in result.stderr
    assert "历史压缩" not in result.stderr and "摘要模型" not in result.stderr
    context = result.stderr.partition("逐轮上下文")[2]
    header = "轮次 System User Assistant 工具定义 工具结果 估算输入 实际输入"
    assert header in " ".join(context.split())
    table, _, _ = context.partition("估算输入峰值")
    first, second = [line.split() for line in table.splitlines() if line.strip()[:1].isdigit()]
    assert first[0] == "1" and first[-1] == "未知"
    assert second[0] == "2" and second[-1] == "0"
    assert first[3] == first[5] == "0"
    assert int(second[3]) > 0 and int(second[5]) > 0
    peak = int(second[6])
    assert f"估算输入峰值 {peak}（第 2 轮）" in context
    assert f"按轮累计估算输入 {int(first[6]) + peak}" in context
    assert "实际输入峰值 0" in context
    assert f"峰值轮工具结果占估算输入 {int(second[5]) / peak:.1%}" in context
    tools = context.partition("峰值轮工具结果（估算 Token）")[2].splitlines()[0].split()
    assert sorted(tools[::2]) == ["fake_logs", "未知工具"]
    assert sum(map(int, tools[1::2])) == int(second[5])


@pytest.mark.parametrize(
    ("window", "peak", "balance", "warnings", "exceeded"),
    [
        (350, "50.0%", "剩余 150", 0, 0),
        (200, "100.0%", "剩余 0", 1, 0),
        (230, "83.3%", "剩余 30", 1, 0),
    ],
)
def test_verbose_budget_tracks_estimates_without_stopping_investigation(
    window: int,
    peak: str,
    balance: str,
    warnings: int,
    exceeded: int,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """详细模式按文件预留量展示预算，预警和恰好达到预算都不触发压缩。"""
    write_model_config(
        tmp_path,
        f"LLM_CONTEXT_WINDOW={window}\n"
        "LLM_RESERVED_OUTPUT_TOKENS=40\n"
        "LLM_CONTEXT_SAFETY_MARGIN=10\n",
    )
    # 首轮两条消息和工具定义共 90 Token，次轮追加助手请求、工具结果后共 150。
    estimator = MagicMock()
    estimator.estimate.return_value = 30
    monkeypatch.setattr(
        cli, "ContextManager", partial(cli.ContextManager, token_estimator=estimator)
    )
    call = ToolCall(tool_call_id="私密标识", name="get_current_time")
    model = FakeLLM(
        Message(role="assistant", tool_calls=[call]),
        Message(role="assistant", content="结论", usage=TokenUsage(prompt_tokens=0)),
    )
    use_model(monkeypatch, model)
    result = CliRunner().invoke(app, ["ask", "私密问题", "-v"])

    assert result.exit_code == 0, result.exception
    assert result.stdout.strip() == "结论"
    feedback = model.histories[1][-1].tool_result
    assert feedback and feedback.status == "success"
    assert "私密" not in result.output and "offline-only-marker" not in result.output
    trace = result.stderr
    assert "逐轮上下文" in trace and "实际输入峰值 0" in trace
    assert f"可用输入预算 {window - 50} Token" in trace
    assert f"估算使用率峰值 {peak}（第 2 轮）" in trace
    assert f"峰值轮{balance} Token" in trace
    assert f"预警 {warnings} 轮" in trace and f"超出预算 {exceeded} 轮" in trace
    assert "停止原因 final_answer" in trace


def test_budget_is_silent_without_verbose(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """显式设置窗口时，普通问答也只输出最终答案。"""
    write_model_config(tmp_path, "LLM_CONTEXT_WINDOW=8192\n")
    use_model(monkeypatch, FakeLLM(Message(role="assistant", content="结论")))
    result = CliRunner().invoke(app, ["ask", "问题"])

    assert result.exit_code == 0 and result.stdout.strip() == "结论"
    assert not result.stderr


def test_history_settings_reach_agent_without_forcing_summary(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """传递摘要上限和近期历史保留比例，窗口充足时仍只有一次主模型调用。"""
    write_model_config(
        tmp_path,
        "LLM_CONTEXT_WINDOW=65536\nLLM_CONTEXT_SAFETY_MARGIN=200\n"
        "LLM_TOOL_RESULT_COMPRESSION_THRESHOLD_TOKENS=900\nLLM_MAX_RETRIES=1\n"
        "DEFAULT_SUMMARY_MAX_TOKENS=300\nDEFAULT_RECENT_HISTORY_RATIO=0.35\n",
    )
    factory = MagicMock(wraps=cli.AgentLoop)
    monkeypatch.setattr(cli, "AgentLoop", factory)
    model = FakeLLM(Message(role="assistant", content="结论"))
    use_model(monkeypatch, model)
    result = CliRunner().invoke(app, ["ask", "问题"])
    assert result.exit_code == 0 and result.stdout.strip() == "结论" and not result.stderr
    arguments = factory.call_args.kwargs
    assert set(arguments) == {"llm", "registry", "config", "context_manager"}
    assert isinstance(arguments["context_manager"], ContextManager)
    assert arguments["registry"].list_names() == BUILTIN_NAMES
    assert arguments["config"] == AgentConfig(
        context_budget=ContextBudget(context_window=65536, safety_margin=200),
        tool_result_compression_threshold_tokens=900,
        max_retries=1,
        summary_max_tokens=300,
        recent_history_ratio=0.35,
    )
    assert len(model.histories) == 1
    prompt = model.histories[0][0].content
    assert prompt and "摘要" in prompt and "read_evidence" in prompt


def test_invalid_window_fails_before_creating_client(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """非法窗口只提示对应配置项，系统同名变量不可补缺。"""
    monkeypatch.setenv("LLM_CONTEXT_WINDOW", "65536")
    write_model_config(tmp_path, "LLM_CONTEXT_WINDOW=-1\n")
    factory = MagicMock()
    monkeypatch.setattr(cli, "OpenAICompatibleClient", factory)
    result = CliRunner().invoke(app, ["ask", "私密问题"])
    assert result.exit_code == 2 and not result.stdout
    assert "LLM_CONTEXT_WINDOW" in result.stderr
    assert "offline-only-marker" not in result.output and "私密" not in result.output
    factory.assert_not_called()


def test_history_fails_safely_when_fixed_input_exceeds_budget(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """固定输入超预算时禁止模型请求，并释放已打开的客户端。"""
    write_model_config(tmp_path, "LLM_CONTEXT_WINDOW=1\n")
    model = FakeLLM()
    client = use_model(monkeypatch, model)
    result = CliRunner().invoke(app, ["ask", "私密问题", "-v"])
    assert result.exit_code == 1 and not result.stdout and "上下文" in result.stderr
    assert "offline-only-marker" not in result.output and "私密" not in result.output
    assert not model.histories
    client.__exit__.assert_called_once()


def test_verbose_history_summary_hides_contents_and_counts_extra_cost(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """实际触发一次历史摘要，终端分列实际用量，隐藏摘要和被覆盖的原始工具消息。"""
    write_model_config(tmp_path, "LLM_CONTEXT_WINDOW=100\n")
    # 固定输入 30，工具批次 110，摘要 10。第二轮必须使用摘要才能发送。
    estimator = MagicMock()
    estimator.estimate.side_effect = lambda text: 100 if text.startswith('{"role":"tool"') else 10
    monkeypatch.setattr(
        cli, "ContextManager", partial(cli.ContextManager, token_estimator=estimator)
    )
    call = ToolCall(tool_call_id="私密标识", name="get_current_time")
    usage = TokenUsage(prompt_tokens=20, completion_tokens=5, total_tokens=25)
    model = FakeLLM(
        Message(role="assistant", tool_calls=[call], usage=usage),
        Message(
            role="assistant",
            content=(
                '{"findings":[{"text":"私密摘要","evidence_ids":[]}],'
                '"hypotheses":[],"counter_evidence":[],"pending_checks":[]}'
            ),
            usage=TokenUsage(prompt_tokens=48, completion_tokens=7, total_tokens=55),
        ),
        Message(role="assistant", content="结论", usage=usage),
    )
    use_model(monkeypatch, model)
    result = CliRunner().invoke(app, ["ask", "私密问题", "-v", "--max-steps", "2"])
    assert result.exit_code == 0 and result.stdout.strip() == "结论"
    assert model.tools[1] == [] and "私密摘要" in (model.histories[2][1].content or "")
    trace = " ".join(result.stderr.split())
    assert "主模型调用次数 2 轮" in trace and "历史压缩 1 次" in trace
    assert "摘要额外用量（服务端） 输入 Token 48 输出 Token 7 总 Token 55" in trace
    assert "调查总用量（含摘要） 输入 Token 88 输出 Token 17 总 Token 105" in trace
    assert "私密" not in result.output and "不完整" not in result.output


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
        write_model_config(tmp_path, f"AGENT_MAX_STEPS={file_value}\n")
    call = ToolCall(tool_call_id="r", name="get_current_time")
    request = Message(role="assistant", content="中间回答", tool_calls=[call])
    model = FakeLLM(*([request] * expected))
    client = use_model(monkeypatch, model)
    result = CliRunner().invoke(app, ["ask", "排查", "--verbose", *options])
    assert result.exit_code == 3 and not result.stdout
    assert len(model.histories) == expected
    system = model.histories[0][0]
    assert system.role == "system" and system.content
    assert f"最多 {expected} 轮" in system.content
    assert "调查未完成" in result.stderr and "max_steps" in result.stderr
    assert "最大轮数" in result.stderr
    assert "中间回答" not in result.output
    client.__exit__.assert_called_once()


def test_configuration_errors_are_safe(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """缺少模型配置和非法文件轮数都应提供中文配置提示，不回显原值。"""
    empty = tmp_path / "empty"
    empty.mkdir()
    monkeypatch.chdir(empty)
    runner = CliRunner()
    missing = runner.invoke(app, ["ask", "问题"])
    assert missing.exit_code == 2 and not missing.stdout
    assert ".env" in missing.stderr and "LLM_API_KEY" in missing.stderr
    (empty / ".env").write_text("AGENT_MAX_STEPS=secret-marker\n", encoding="utf-8")
    invalid = runner.invoke(app, ["ask", "问题"])
    assert invalid.exit_code == 2 and not invalid.stdout
    assert "AGENT_MAX_STEPS" in invalid.stderr and "secret-marker" not in invalid.output


@pytest.mark.parametrize(
    "key",
    [
        "LLM_TIMEOUT_SECONDS",
        "LLM_MAX_RETRIES",
        "LLM_CONTEXT_WINDOW",
        "LLM_RESERVED_OUTPUT_TOKENS",
        "LLM_CONTEXT_SAFETY_MARGIN",
        "LLM_TOOL_RESULT_COMPRESSION_THRESHOLD_TOKENS",
    ],
)
def test_invalid_settings_report_only_safe_setting_names(
    key: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """配置错误仅指出需要检查的字段，不回显原值或启动模型。"""
    write_model_config(tmp_path, f"{key}=private-value\n")
    factory = MagicMock(side_effect=AssertionError("不应初始化客户端"))
    monkeypatch.setattr(cli, "OpenAICompatibleClient", factory)
    result = CliRunner().invoke(app, ["ask", "排查"])
    assert result.exit_code == 2 and not result.stdout
    assert key in result.stderr and "private-value" not in result.stderr
    factory.assert_not_called()


def test_invalid_budget_combination_only_names_affected_settings(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """预留量耗尽窗口时，客户端创建前只提示相关配置名，不展示配置值。"""
    write_model_config(
        tmp_path,
        "LLM_CONTEXT_WINDOW=1357\nLLM_RESERVED_OUTPUT_TOKENS=1234\nLLM_CONTEXT_SAFETY_MARGIN=123\n",
    )
    factory = MagicMock(side_effect=AssertionError("不应初始化客户端"))
    monkeypatch.setattr(cli, "OpenAICompatibleClient", factory)
    result = CliRunner().invoke(app, ["ask", "私密问题", "-v"])

    assert result.exit_code == 2 and not result.stdout
    for key in ("LLM_CONTEXT_WINDOW", "LLM_RESERVED_OUTPUT_TOKENS", "LLM_CONTEXT_SAFETY_MARGIN"):
        assert key in result.stderr
    for hidden in ("1357", "1234", "123", "offline-only-marker", "私密问题"):
        assert hidden not in result.output
    factory.assert_not_called()


@pytest.mark.parametrize("value", ["1", "ignored-marker"])
def test_old_limits_do_not_interrupt_investigation(
    value: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, clock: FakeClock
) -> None:
    """旧配置不再生效，调用次数、用量和耗时都只用于统计。"""
    legacy = (
        "AGENT_MAX_TOOL_CALLS",
        "AGENT_MAX_TOTAL_TOKENS",
        "AGENT_TIMEOUT_SECONDS",
        "TOOL_TIMEOUT_SECONDS",
    )
    write_model_config(tmp_path, "".join(f"{key}={value}\n" for key in legacy))
    message = Message(
        role="assistant",
        content="中间回答",
        tool_calls=[
            ToolCall(tool_call_id="r", name="get_current_time"),
            ToolCall(tool_call_id="s", name="get_current_time"),
        ],
        usage=TokenUsage(prompt_tokens=30, completion_tokens=10, total_tokens=40),
    )

    def answer(history: Sequence[Message]) -> Message:
        """收到两条有效的工具结果后推进时钟并返回答案。"""
        for item in history[-2:]:
            assert item.tool_result and item.tool_result.status == "success"
        clock.sleep(180)
        return Message(
            role="assistant",
            content="调查结果",
            usage=TokenUsage(prompt_tokens=7, completion_tokens=3, total_tokens=10),
        )

    use_model(monkeypatch, FakeLLM(message, answer))
    result = CliRunner().invoke(app, ["ask", "排查", "-v"])
    assert result.exit_code == 0 and result.stdout.strip() == "调查结果"
    assert "停止原因 final_answer" in result.stderr and "中间回答" not in result.output
    assert "工具执行次数 2" in result.stderr and "总耗时 180.00 秒" in result.stderr
    assert "输入 Token 37" in result.stderr and "输出 Token 13" in result.stderr
    assert "实际输入峰值 30" in result.stderr
    assert "总 Token 50" in result.stderr and "不完整" not in result.stderr
    assert "ignored-marker" not in result.output


def test_retry_counts_requests_separately_from_rounds(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, clock: FakeClock
) -> None:
    """重试增加请求数，不额外消耗模型轮数。"""
    monkeypatch.setenv("LLM_MAX_RETRIES", "0")
    write_model_config(tmp_path, "LLM_MAX_RETRIES=1\n")
    model = FakeLLM(
        LLMTimeoutError("私密信息"), Message(role="assistant", content="回答"), sleep=clock.sleep
    )
    use_model(monkeypatch, model)
    result = CliRunner().invoke(app, ["ask", "问题", "--max-steps", "1", "-v"])
    assert result.exit_code == 0 and result.stdout.strip() == "回答"
    assert "模型调用次数 1 轮" in result.stderr and "模型总请求次数 2" in result.stderr
    assert "重试次数 1" in result.stderr and "私密信息" not in result.stderr
    assert clock.waits == [1] and "总耗时 1.00 秒" in result.stderr


def test_interrupted_tool_batch_exits_without_another_model_request(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """工作线程的中断交由 CLI 处理，保持退出码与错误脱敏约定。"""
    calls = [ToolCall(tool_call_id=str(i), name="get_current_time") for i in range(2)]
    model = FakeLLM(Message(role="assistant", tool_calls=calls))
    manager = use_model(monkeypatch, model)
    monkeypatch.setattr(
        "microsre.tools.builtin.current_time.GetCurrentTime.execute",
        MagicMock(side_effect=KeyboardInterrupt("private-marker")),
    )
    result = CliRunner().invoke(app, ["ask", "查询时间", "-v"])
    assert result.exit_code == 130 and not result.stdout and "中断" in result.stderr
    assert "private-marker" not in result.output and len(model.histories) == 1
    manager.__exit__.assert_called_once()


def test_retry_stops_at_file_limit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, clock: FakeClock
) -> None:
    """文件只允许重试一次时，连续两次超时后不应继续请求模型。"""
    write_model_config(tmp_path, "LLM_MAX_RETRIES=1\n")
    model = FakeLLM(
        LLMTimeoutError("首次超时"),
        LLMTimeoutError("再次超时"),
        Message(role="assistant", content="超出重试次数"),
        sleep=clock.sleep,
    )
    use_model(monkeypatch, model)
    result = CliRunner().invoke(app, ["ask", "问题"])
    assert result.exit_code == 1 and not result.stdout
    assert len(model.histories) == 2 and "模型请求超时" in result.stderr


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
    write_model_config(tmp_path, "LLM_MAX_RETRIES=0\n")

    def fail(history: Sequence[Message]) -> Message:
        """模拟模型请求过程中失败。"""
        raise error

    client = use_model(monkeypatch, FakeLLM(fail))
    result = CliRunner().invoke(app, ["ask", "敏感问题", "--verbose"])
    assert result.exit_code == code
    assert not result.stdout and notice in result.stderr
    assert "私密信息" not in result.output and "敏感问题" not in result.output
    client.__exit__.assert_called_once()


def test_ask_continues_with_raw_choice_and_displays_report(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """每次 ask 独立退出，只列出本次工具，通过会话传递用户选择和报告。"""
    clarify = ToolCall(
        tool_call_id="q",
        name="ask_user",
        arguments={"question": "查哪个服务？", "options": ["订单", "支付"]},
    )
    report = ToolCall(
        tool_call_id="r",
        name="submit_report",
        arguments={
            "assessment": "insufficient_evidence",
            "summary": "暂时缺少样本",
            "findings": [],
            "affected_services": [],
            "hypotheses": [],
            "propagation": [],
            "pending_checks": ["核对支付服务日志"],
            "recommendations": [],
        },
    )
    answer = ToolCall(tool_call_id="a", name="reply_to_user", arguments={"message": "仍需核实。"})
    model = FakeLLM(
        *(Message(role="assistant", tool_calls=[call]) for call in (clarify, report, answer))
    )
    use_model(monkeypatch, model)
    runner = CliRunner()
    first = runner.invoke(app, ["ask", "调查"])
    assert first.exit_code == 0 and not first.stderr
    assert "查哪个服务？\n1. 订单\n2. 支付" in first.stdout
    assert len(model.histories) == 1
    second = runner.invoke(app, ["ask", "  3  ", "-v"])
    assert second.exit_code == 0
    assert "证据不足" in second.stdout and "核对支付服务日志" in second.stdout
    assert model.histories[1][-1].content == "  3  "
    assert "ask_user" not in second.stderr and "submit_report" in second.stderr
    assert "工具调用次数 1" in second.stderr and "暂时缺少样本" not in second.stderr
    third = runner.invoke(app, ["ask", "结论呢？"])
    assert third.exit_code == 0 and third.stdout.strip() == "仍需核实。"
    assert model.histories[2][-3].tool_calls == [report]
    assert model.histories[2][-2].tool_result.result == "诊断报告已成功提交"
    path = tmp_path / ".microsre" / "session.jsonl"
    assert path.exists()
    path.write_text("private-marker", encoding="utf-8")
    failed = runner.invoke(app, ["ask", "重试"])
    assert failed.exit_code == 1 and "会话文件损坏" in failed.stderr
    assert "private-marker" not in failed.output and len(model.histories) == 3


def test_clear_does_not_require_configuration(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """清除损坏文件也不解析模型配置、不加载工具和远端连接。"""
    for name in ("load_run_settings", "load_tool_registry", "OpenAICompatibleClient"):
        monkeypatch.setattr(cli, name, MagicMock(side_effect=AssertionError(name)))
    folder = tmp_path / ".microsre"
    folder.mkdir()
    path = folder / "session.jsonl"
    path.write_text("broken", encoding="utf-8")
    (tmp_path / "tools.toml").write_text("invalid")
    for _ in range(2):
        result = CliRunner().invoke(app, ["clear"])
        assert result.exit_code == 0 and "已清空" in result.stdout
        assert not path.exists() and (tmp_path / ".env").exists()
