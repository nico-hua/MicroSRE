"""验证 Loki 的独立开关、命令级资源管理和指标到日志的跨轮调查。"""

from collections.abc import Callable, Sequence
from pathlib import Path
from threading import Barrier
from typing import Any
from unittest.mock import Mock, patch

import httpx
import pytest
from mcp import types
from typer.testing import CliRunner

from microsre.agent.loop import AgentLoop
from microsre.agent.messages import Message, ToolCall
from microsre.cli import app
from microsre.config import AgentConfig, LokiSettings, load_tool_settings
from microsre.context.manager import ContextManager
from microsre.tools.loader import ToolLoadError, load_tool_registry
from tests.fakes import BUILTIN_NAMES, FakeLLM

LOKI = """
[loki]
enabled = true
url = "https://logs.invalid/proxy"
"""
PROMETHEUS = """
[prometheus]
enabled = true
url = "https://metrics.invalid"
"""
MCP = """
[mcp_servers.cluster]
enabled = true
url = "https://cluster.invalid/mcp"
allowed_tools = ["pods"]
"""


@pytest.fixture
def config_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """把每条命令执行在独立目录中，不读取用户配置。"""
    monkeypatch.chdir(tmp_path)
    return tmp_path / "tools.toml"


def _mock_pools(
    monkeypatch: pytest.MonkeyPatch, respond: Callable[[httpx.Request], httpx.Response]
) -> list[httpx.Client]:
    """只替换底层传输，记录实际打开的连接池以核对复用和释放。"""
    pools: list[httpx.Client] = []
    client = httpx.Client

    def create(**options: Any) -> httpx.Client:
        """将两个数据源的 HTTP 都限定在离线传输层。"""
        options["transport"] = httpx.MockTransport(respond)
        pools.append(client(**options))
        return pools[-1]

    monkeypatch.setattr(httpx, "Client", create)
    return pools


@pytest.mark.parametrize("content", [None, "[loki]", '[loki]\nurl = "http://localhost:3100"'])
def test_disabled_by_default(
    config_file: Path, monkeypatch: pytest.MonkeyPatch, content: str | None
) -> None:
    """缺少启用开关时不创建客户端，环境变量也无法启用。"""
    monkeypatch.setenv("LOKI_ENABLED", "true")
    monkeypatch.setenv("LOKI_URL", "https://logs.invalid")
    if content is not None:
        config_file.write_text(content, encoding="utf-8")
    assert not load_tool_settings().loki.enabled
    with (
        patch("microsre.tools.loader.LokiClient", side_effect=AssertionError),
        load_tool_registry() as registry,
    ):
        assert registry.list_names() == BUILTIN_NAMES


@pytest.mark.parametrize(
    "content",
    [
        "[loki]\nenabled = true",
        "[loki]\nenabled = 1",
        "[loki]\nenabled = 'false'",
        "[loki]\nurl = 3100",
        "[loki]\nurl = 'file:///private-marker'",
        "[loki]\nurl = 'https://user:private-marker@logs.invalid'",
        "[loki]\nurl = 'https://logs.invalid/?key=private-marker'",
        "[loki]\nurl = 'https://logs.invalid#private-marker'",
        "[loki]\nurl = 'https://user%40logs.invalid'",
        "[loki]\ntimeout_seconds = 1",
        "[tools.loki]",
        "[tools]\nbuiltin = ['query_loki']",
    ],
)
def test_invalid_configuration(config_file: Path, content: str) -> None:
    """在装配前拒绝非法配置，隐藏不安全的端点信息。"""
    config_file.write_text(content, encoding="utf-8")
    with patch("microsre.tools.loader.LokiClient", side_effect=AssertionError):
        result = CliRunner().invoke(app, ["tools", "list"])
    assert result.exit_code == 2 and "loki" in result.stderr.lower()
    assert "private-marker" not in result.output and "logs.invalid" not in result.output


@pytest.mark.parametrize(
    ("content", "expected", "pool_count"),
    [
        ("[tools]\nbuiltin = []\n" + LOKI, ["query_loki"], 1),
        (LOKI, [*BUILTIN_NAMES, "query_loki"], 1),
        (
            PROMETHEUS + "[loki]\nenabled = false",
            [*BUILTIN_NAMES, "list_metrics", "query_prometheus"],
            1,
        ),
        (
            LOKI + PROMETHEUS,
            [*BUILTIN_NAMES, "list_metrics", "query_prometheus", "query_loki"],
            2,
        ),
    ],
)
def test_list_without_probing(
    config_file: Path,
    monkeypatch: pytest.MonkeyPatch,
    content: str,
    expected: list[str],
    pool_count: int,
) -> None:
    """各来源可独立启停，不依赖配置表顺序、模型配置或在线探测。"""
    config_file.write_text(content, encoding="utf-8-sig")
    settings = load_tool_settings()
    assert isinstance(settings.loki, LokiSettings) and "logs.invalid" not in repr(settings)
    respond = Mock(side_effect=AssertionError)
    pools = _mock_pools(monkeypatch, respond)
    with patch("microsre.cli.app.load_run_settings", side_effect=AssertionError):
        result = CliRunner().invoke(app, ["tools", "list"])
    respond.assert_not_called()
    assert result.exit_code == 0 and ".invalid" not in result.output
    assert [line.split()[0] for line in result.stdout.splitlines()] == expected
    assert len(pools) == pool_count and all(client.is_closed for client in pools)


@pytest.mark.parametrize("error", [RuntimeError, KeyboardInterrupt])
def test_release_on_abort(
    config_file: Path, monkeypatch: pytest.MonkeyPatch, error: type[BaseException]
) -> None:
    """后续调查异常或中断时，指标、日志和 MCP 三类资源都要释放。"""
    config_file.write_text(MCP + LOKI + PROMETHEUS, encoding="utf-8")
    pools = _mock_pools(monkeypatch, Mock(side_effect=AssertionError))
    with patch("microsre.tools.loader.mcp_connections") as connections:
        connect = connections.return_value.__enter__.return_value
        connect.return_value.list_tools.return_value = [
            types.Tool(name="pods", inputSchema={"type": "object"})
        ]
        with pytest.raises(error, match="abort"), load_tool_registry() as registry:
            assert registry.list_names()[-2:] == ["query_loki", "cluster__pods"]
            assert len(pools) == 2 and not any(c.is_closed for c in pools)
            raise error("abort")
        connections.return_value.__exit__.assert_called_once()
    assert all(client.is_closed for client in pools)


def test_rollback_on_loki_registration_failure(
    config_file: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """日志工具初始化失败时释放所有已打开的客户端并隐藏异常正文。"""
    config_file.write_text(PROMETHEUS + LOKI, encoding="utf-8")
    pools = _mock_pools(monkeypatch, Mock(side_effect=AssertionError))
    with (
        patch("microsre.tools.loader.QueryLoki", side_effect=ValueError("private-marker")),
        pytest.raises(ToolLoadError, match="Loki") as captured,
        load_tool_registry(),
    ):
        pytest.fail("不能返回部分注册的工具")
    assert "private-marker" not in str(captured.value)
    assert len(pools) == 2 and all(client.is_closed for client in pools)


def test_concurrent_queries_share_pool(config_file: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """同轮两个日志查询同时进入传输层，调用标识和对应日志保持配对。"""
    config_file.write_text(LOKI, encoding="utf-8")
    entered = Barrier(2, timeout=5)

    def respond(request: httpx.Request) -> httpx.Response:
        """用屏障验证真实并发，按实际请求回送不同日志。"""
        entered.wait()
        stream = {"stream": {}, "values": [["1767225600000000001", request.url.params["query"]]]}
        data = {"resultType": "streams", "result": [stream]}
        return httpx.Response(200, json={"status": "success", "data": data})

    pools = _mock_pools(monkeypatch, respond)
    calls = [
        ToolCall(tool_call_id=name, name="query_loki", arguments={"query": f'{{app="{name}"}}'})
        for name in ("first", "second")
    ]
    with load_tool_registry() as registry:
        replies = registry.execute_batch(calls)
        assert len(pools) == 1 and not pools[0].is_closed
        assert not pools[0].trust_env and not pools[0].follow_redirects
    assert pools[0].is_closed
    for call, reply in zip(calls, replies, strict=True):
        assert reply.tool_call_id == call.tool_call_id and isinstance(reply.result, dict)
        assert reply.result["data"] == [
            {"timestamp_ns": "1767225600000000001", "labels": {}, "line": call.arguments["query"]}
        ]


def test_agent_follows_metric_to_logs(config_file: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """从实际指标结果选择服务和窗口，再根据日志回填的错误和追踪标识回答。"""
    config_file.write_text(PROMETHEUS + LOKI, encoding="utf-8")
    start, end = "2026-01-01T00:00:00Z", "2026-01-01T00:00:30Z"
    promql = 'sum by (service) (rate(microsre_http_requests_total{status_code=~"5.."}[30s]))'
    requests: list[httpx.Request] = []

    def respond(request: httpx.Request) -> httpx.Response:
        """只接受两条有先后依赖的只读查询。"""
        requests.append(request)
        assert request.method == "GET"
        params = request.url.params
        assert (params["start"], params["end"]) == (start, end)
        if len(requests) == 1:
            assert request.url.host == "metrics.invalid"
            assert request.url.path == "/api/v1/query_range" and params["query"] == promql
            series = [
                {"metric": {"service": "order"}, "values": [[1767225615, "0"]]},
                {"metric": {"service": "payment"}, "values": [[1767225615, "2"]]},
            ]
            data = {"resultType": "matrix", "result": series}
        else:
            assert request.url.host == "logs.invalid"
            assert request.url.path == "/proxy/loki/api/v1/query_range"
            assert params["query"] == '{service_name="payment"} | json | status_code >= 500'
            line = (
                '{"status_code":503,"dependency":"redis","error_code":"dependency_unavailable",'
                '"trace_id":"11111111111111111111111111111111","password":"private-marker"}'
            )
            stream = {
                "stream": {"service_name": "payment"},
                "values": [["1767225615000000012", line]],
            }
            data = {"resultType": "streams", "result": [stream]}
        return httpx.Response(200, json={"status": "success", "data": data})

    def inspect_service(history: Sequence[Message]) -> Message:
        """仅针对错误频率大于零的序列请求同一时间段的日志。"""
        previous = history[-1].tool_result
        assert previous and previous.tool_call_id == "metrics" and isinstance(previous.result, dict)
        result = previous.result
        assert result["source"] == "prometheus" and result["result_type"] == "matrix"
        assert isinstance(result["data"], list)
        series: list[Any] = result["data"]
        (service,) = [
            item["metric"]["service"] for item in series if float(item["values"][0][1]) > 0
        ]
        call = ToolCall(
            tool_call_id="logs",
            name="query_loki",
            arguments={
                "query": f'{{service_name="{service}"}} | json | status_code >= 500',
                "start": result["start"],
                "end": result["end"],
            },
        )
        return Message(role="assistant", tool_calls=[call])

    def answer(history: Sequence[Message]) -> Message:
        """模型只收到脱敏结果，同时保留跨服务调查所需的追踪标识。"""
        previous = history[-1].tool_result
        assert previous and previous.tool_call_id == "logs" and isinstance(previous.result, dict)
        result = previous.result
        assert result["source"] == "loki" and result["result_type"] == "streams"
        assert "private-marker" not in str(history)
        entries = result["data"]
        assert isinstance(entries, list) and isinstance(entries[0], dict)
        line = entries[0]["line"]
        assert isinstance(line, dict)
        detail = f"{line['dependency']} {line['error_code']}，trace_id={line['trace_id']}"
        return Message(role="assistant", content=detail)

    pools = _mock_pools(monkeypatch, respond)
    first = ToolCall(
        tool_call_id="metrics",
        name="query_prometheus",
        arguments={"query": promql, "start": start, "end": end},
    )
    model = FakeLLM(Message(role="assistant", tool_calls=[first]), inspect_service, answer)
    with load_tool_registry() as registry:
        result = AgentLoop(
            model, registry=registry, config=AgentConfig(), context_manager=ContextManager()
        ).run("哪些服务出现 5xx？核对同一时段的日志。")
    assert result.final_answer == "redis dependency_unavailable，trace_id=" + "1" * 32
    assert len(requests) == result.stats.tool_execution_count == result.tool_call_count == 2
    assert result.model_call_count == 3 and model.histories[-1] == result.messages[:-1]
    assert len(pools) == 2 and all(client.is_closed for client in pools)
