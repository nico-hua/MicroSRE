"""验证 Tempo 的配置、共享客户端生命周期以及两条跨轮调查路径。"""

import json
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
from microsre.config import AgentConfig, TempoSettings, load_tool_settings
from microsre.context.manager import ContextManager
from microsre.tools.loader import ToolLoadError, load_tool_registry
from tests.fakes import BUILTIN_NAMES, FakeLLM

TEMPO = '[tempo]\nenabled=true\nurl="https://traces.invalid/proxy"\n'
LOKI = '[loki]\nenabled=true\nurl="https://logs.invalid"\n'
PROMETHEUS = '[prometheus]\nenabled=true\nurl="https://metrics.invalid"\n'
MCP = """
[mcp_servers.cluster]
enabled = true
url = "https://cluster.invalid/mcp"
allowed_tools = ["pods"]
"""
TRACE_ID = "0123456789abcdef" * 2
SERVER_ID = "abcdef0123456789"
TRACEQL = '{ resource.service.name = "payment" && status = error }'
START, END = "2026-01-01T00:00:00Z", "2026-01-01T00:00:30Z"


@pytest.fixture
def config_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """隔离当前工作目录，不读取实际工具配置。"""
    monkeypatch.chdir(tmp_path)
    return tmp_path / "tools.toml"


def _mock_pools(
    monkeypatch: pytest.MonkeyPatch, respond: Callable[[httpx.Request], httpx.Response]
) -> list[httpx.Client]:
    """保留真实连接池生命周期和请求编码，只替换 HTTP 传输层。"""
    pools: list[httpx.Client] = []
    client = httpx.Client

    def create(**options: Any) -> httpx.Client:
        """每次构造均记录新客户端，便于检查查询期间复用及退出后释放。"""
        options["transport"] = httpx.MockTransport(respond)
        pools.append(client(**options))
        return pools[-1]

    monkeypatch.setattr(httpx, "Client", create)
    return pools


@pytest.mark.parametrize("content", [None, "[tempo]", '[tempo]\nurl="http://localhost:3200"'])
def test_disabled_by_default(
    config_file: Path, monkeypatch: pytest.MonkeyPatch, content: str | None
) -> None:
    """未显式启用时，即使存在环境变量也不能初始化 Tempo。"""
    monkeypatch.setenv("TEMPO_ENABLED", "true")
    monkeypatch.setenv("TEMPO_URL", "https://traces.invalid")
    if content is not None:
        config_file.write_text(content, encoding="utf-8")
    settings = load_tool_settings()
    assert isinstance(settings.tempo, TempoSettings) and not settings.tempo.enabled
    with (
        patch("microsre.tools.loader.TempoClient", side_effect=AssertionError),
        load_tool_registry() as registry,
    ):
        assert registry.list_names() == BUILTIN_NAMES


@pytest.mark.parametrize(
    "table",
    [
        "[tempo]\nenabled=true",
        "[tempo]\nenabled=1",
        "[tempo]\nenabled='false'",
        "[tempo]\nurl=3200",
        "[tempo]\nurl='file:///private-marker'",
        "[tempo]\nurl='https://user:private-marker@traces.invalid'",
        "[tempo]\nurl='https://user%40traces.invalid'",
        "[tempo]\nurl='https://traces.invalid?token=private-marker'",
        "[tempo]\nurl='https://traces.invalid#private-marker'",
        "[tempo]\ntimeout_seconds=1",
        "[tools.tempo]",
        "[tools]\nbuiltin=['get_trace']",
        "[tools]\nbuiltin=['search_traces']",
    ],
)
def test_invalid_settings(config_file: Path, table: str) -> None:
    """错误的配置在创建连接前被拒绝，不向终端输出私密数据。"""
    config_file.write_text(table, encoding="utf-8")
    with patch("microsre.tools.loader.TempoClient", side_effect=AssertionError):
        result = CliRunner().invoke(app, ["tools", "list"])
    assert result.exit_code == 2 and "tools.toml" in result.stderr
    assert "private-marker" not in result.output and "traces.invalid" not in result.output


@pytest.mark.parametrize(
    ("config", "names", "count"),
    [
        ("[tools]\nbuiltin=[]\n" + TEMPO, ["search_traces", "get_trace"], 1),
        (TEMPO, [*BUILTIN_NAMES, "search_traces", "get_trace"], 1),
        (LOKI + "[tempo]\nenabled=false", [*BUILTIN_NAMES, "query_loki"], 1),
        (
            TEMPO + LOKI + PROMETHEUS,
            [
                *BUILTIN_NAMES,
                "list_metrics",
                "query_prometheus",
                "query_loki",
                "search_traces",
                "get_trace",
            ],
            3,
        ),
    ],
)
def test_list_without_probing(
    config_file: Path, monkeypatch: pytest.MonkeyPatch, config: str, names: list[str], count: int
) -> None:
    """配置表顺序不影响加载顺序，列工具无需模型配置或数据源探测。"""
    config_file.write_text(config, encoding="utf-8-sig")
    assert ".invalid" not in repr(load_tool_settings())
    respond = Mock(side_effect=AssertionError)
    pools = _mock_pools(monkeypatch, respond)
    with patch("microsre.cli.app.load_run_settings", side_effect=AssertionError):
        result = CliRunner().invoke(app, ["tools", "list"])
    respond.assert_not_called()
    assert result.exit_code == 0 and ".invalid" not in result.output
    assert [line.split()[0] for line in result.stdout.splitlines()] == names
    assert len(pools) == count and all(pool.is_closed for pool in pools)


@pytest.mark.parametrize("failure", [RuntimeError, KeyboardInterrupt])
def test_release_on_abort(
    config_file: Path, monkeypatch: pytest.MonkeyPatch, failure: type[BaseException]
) -> None:
    """异常和用户中断均释放已打开的 Tempo 与 MCP 会话。"""
    config_file.write_text(MCP + TEMPO, encoding="utf-8")
    pools = _mock_pools(monkeypatch, Mock(side_effect=AssertionError))
    with patch("microsre.tools.loader.mcp_connections") as connections:
        connect = connections.return_value.__enter__.return_value
        connect.return_value.list_tools.return_value = [
            types.Tool(name="pods", inputSchema={"type": "object"})
        ]
        with pytest.raises(failure, match="abort"), load_tool_registry() as registry:
            assert registry.list_names()[-3:] == ["search_traces", "get_trace", "cluster__pods"]
            assert len(pools) == 1 and not pools[0].is_closed
            raise failure("abort")
        connections.return_value.__exit__.assert_called_once()
    assert pools[0].is_closed


def test_rollback_on_registration_failure(
    config_file: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """最后一个工具创建失败时不交付部分工具，释放当前和之前的数据源。"""
    config_file.write_text(LOKI + TEMPO, encoding="utf-8")
    pools = _mock_pools(monkeypatch, Mock(side_effect=AssertionError))
    with (
        patch("microsre.tools.loader.GetTrace", side_effect=ValueError("private-marker")),
        pytest.raises(ToolLoadError, match="Tempo") as captured,
        load_tool_registry(),
    ):
        pytest.fail("不应返回只注册了搜索工具的注册器")
    assert "private-marker" not in str(captured.value)
    assert len(pools) == 2 and all(pool.is_closed for pool in pools)


def _tempo_reply(request: httpx.Request) -> httpx.Response:
    """验证两个 Tempo 接口实际收到的请求，并用同一组标识构造摘要和详情。"""
    assert request.method == "GET" and request.url.host == "traces.invalid"
    assert request.headers["accept"] == "application/json"
    if request.url.path == "/proxy/api/search":
        assert dict(request.url.params) == {
            "q": TRACEQL,
            "start": "1767225600",
            "end": "1767225630",
            "limit": "11",
        }
        hit = {
            "traceID": TRACE_ID,
            "rootServiceName": "payment",
            "rootTraceName": "POST /payments",
            "startTimeUnixNano": "1767225615000000000",
            "durationMs": 75,
        }
        return httpx.Response(200, json={"traces": [hit]})

    assert request.url.path == f"/proxy/api/traces/{TRACE_ID}" and not request.url.query
    span = {
        "traceId": TRACE_ID,
        "spanId": SERVER_ID,
        "name": "POST /payments",
        "kind": "SPAN_KIND_SERVER",
        "startTimeUnixNano": "1767225615000000000",
        "endTimeUnixNano": "1767225615075000000",
        "status": {"code": "STATUS_CODE_ERROR", "message": "private-marker"},
        "attributes": [{"key": "error.type", "value": {"stringValue": "dependency_timeout"}}],
    }
    service = {"key": "service.name", "value": {"stringValue": "payment"}}
    batch = {"resource": {"attributes": [service]}, "scopeSpans": [{"spans": [span]}]}
    return httpx.Response(200, json={"batches": [batch]})


def _search() -> ToolCall:
    """以固定窗口搜索，避免依赖系统时间。"""
    return ToolCall(
        tool_call_id="search",
        name="search_traces",
        arguments={"query": TRACEQL, "start": START, "end": END},
    )


def test_concurrent_search_and_get_share_one_pool(
    config_file: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """两种请求能同时进入传输层，结果仍按调用 ID 有序返回。"""
    config_file.write_text(TEMPO, encoding="utf-8")
    entered = Barrier(2, timeout=5)

    def respond(request: httpx.Request) -> httpx.Response:
        """两次请求须在超时前同时到达。"""
        entered.wait()
        return _tempo_reply(request)

    pools = _mock_pools(monkeypatch, respond)
    detail = ToolCall(tool_call_id="get", name="get_trace", arguments={"trace_id": TRACE_ID})
    with load_tool_registry() as registry:
        search, trace = registry.execute_batch([_search(), detail])
        assert len(pools) == 1 and not pools[0].is_closed
        assert not pools[0].trust_env and not pools[0].follow_redirects
    assert pools[0].is_closed
    assert search.tool_call_id == "search" and isinstance(search.result, dict)
    assert trace.tool_call_id == "get" and isinstance(trace.result, dict)
    assert search.result["result_type"] == "traces"
    assert trace.result["result_type"] == "trace" and trace.result["trace_id"] == TRACE_ID


def _feedback(history: Sequence[Message], call_id: str) -> dict[str, Any]:
    """核对模型本轮实际收到的结果和前一轮的请求，拒绝顺序错配或敏感内容。"""
    assert history[-2].role == "assistant" and history[-2].tool_calls[0].tool_call_id == call_id
    previous = history[-1].tool_result
    assert history[-1].role == "tool" and previous and previous.tool_call_id == call_id
    assert isinstance(previous.result, dict) and "private-marker" not in str(history)
    return previous.result


def _get(trace_id: str) -> Message:
    """仅把上一轮拿到的 Trace ID 交给详情工具。"""
    call = ToolCall(tool_call_id="detail", name="get_trace", arguments={"trace_id": trace_id})
    return Message(role="assistant", tool_calls=[call])


def _answer(history: Sequence[Message]) -> Message:
    """从实际回填的 SERVER Span 提取耗时与错误证据。"""
    detail = _feedback(history, "detail")
    assert detail["source"] == "tempo" and detail["trace_id"] == TRACE_ID
    assert detail["found"] and not detail["partial"] and not detail["truncated"]
    assert detail["count"] == detail["total_spans"] == 1
    (span,) = detail["data"]
    assert span["span_id"] == SERVER_ID and span["kind"] == "SERVER" and span["status"] == "ERROR"
    assert span["name"] == "POST /payments" and span["duration_ms"] == 75
    text = f"{span['service']} 的 {span['name']} 记录了 {span['attributes']['error.type']}"
    return Message(role="assistant", content=text)


def test_agent_follows_search_hit(config_file: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """从搜索摘要里的 Trace ID 回查详情，无需其他可观测性数据源。"""
    config_file.write_text(TEMPO, encoding="utf-8")
    respond = Mock(side_effect=_tempo_reply)
    pools = _mock_pools(monkeypatch, respond)

    def fetch(history: Sequence[Message]) -> Message:
        """校验摘要的服务、操作和时间，再选择匹配的调用链。"""
        result = _feedback(history, "search")
        assert result["source"] == "tempo" and result["result_type"] == "traces"
        assert (result["start"], result["end"]) == (START, END)
        (hit,) = result["data"]
        assert hit["root_service"] == "payment" and hit["root_name"] == "POST /payments"
        assert hit["duration_ms"] == 75 and hit["start_time_ns"] == "1767225615000000000"
        return _get(hit["trace_id"])

    model = FakeLLM(Message(role="assistant", tool_calls=[_search()]), fetch, _answer)
    with load_tool_registry() as registry:
        result = AgentLoop(
            model, registry=registry, config=AgentConfig(), context_manager=ContextManager()
        ).run("检查错误调用链。")
    assert result.final_answer == "payment 的 POST /payments 记录了 dependency_timeout"
    assert respond.call_count == result.stats.tool_execution_count == result.tool_call_count == 2
    assert result.model_call_count == 3 and model.histories[-1] == result.messages[:-1]
    assert len(pools) == 1 and pools[0].is_closed


def test_agent_follows_metrics_and_logs(config_file: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """指标筛选异常服务，日志定位具体请求，按同一跳的标识核对调用链。"""
    config_file.write_text(PROMETHEUS + LOKI + TEMPO, encoding="utf-8")
    promql = "sum by (service) (rate(microsre_dependency_errors_total[30s]))"
    hosts: list[str] = []

    def respond(request: httpx.Request) -> httpx.Response:
        """只接受同一窗口的两次范围查询，以及一次直接按 ID 获取详情的请求。"""
        hosts.append(request.url.host)
        if request.url.host == "traces.invalid":
            return _tempo_reply(request)
        params = request.url.params
        assert request.method == "GET" and (params["start"], params["end"]) == (START, END)
        if request.url.host == "metrics.invalid":
            assert request.url.path == "/api/v1/query_range" and params["query"] == promql
            series = [
                {"metric": {"service": "order"}, "values": [[1767225615, "0"]]},
                {"metric": {"service": "payment"}, "values": [[1767225615, "2"]]},
            ]
            data = {"resultType": "matrix", "result": series}
        else:
            assert request.url.path == "/loki/api/v1/query_range"
            assert params["query"] == '{service_name="payment"} | json | status_code >= 500'
            line = json.dumps(
                {
                    "trace_id": TRACE_ID,
                    "span_id": SERVER_ID,
                    "status_code": 504,
                    "password": "private-marker",
                }
            )
            stream = {
                "stream": {"service_name": "payment"},
                "values": [["1767225615075000000", line]],
            }
            data = {"resultType": "streams", "result": [stream]}
        return httpx.Response(200, json={"status": "success", "data": data})

    def inspect_service(history: Sequence[Message]) -> Message:
        """从返回的序列中选择错误频率非零的服务，沿用指标窗口。"""
        metrics = _feedback(history, "metrics")
        assert metrics["source"] == "prometheus" and metrics["result_type"] == "matrix"
        (service,) = [
            row["metric"]["service"] for row in metrics["data"] if float(row["values"][0][1]) > 0
        ]
        call = ToolCall(
            tool_call_id="logs",
            name="query_loki",
            arguments={
                "query": f'{{service_name="{service}"}} | json | status_code >= 500',
                "start": metrics["start"],
                "end": metrics["end"],
            },
        )
        return Message(role="assistant", tool_calls=[call])

    def from_logs(history: Sequence[Message]) -> Message:
        """从日志直接进入详情，不额外发起搜索。"""
        logs = _feedback(history, "logs")
        assert logs["source"] == "loki" and logs["result_type"] == "streams"
        line = logs["data"][0]["line"]
        assert line["span_id"] == SERVER_ID and line["status_code"] == 504
        return _get(line["trace_id"])

    pools = _mock_pools(monkeypatch, respond)
    first = ToolCall(
        tool_call_id="metrics",
        name="query_prometheus",
        arguments={"query": promql, "start": START, "end": END},
    )
    model = FakeLLM(
        Message(role="assistant", tool_calls=[first]), inspect_service, from_logs, _answer
    )
    with load_tool_registry() as registry:
        result = AgentLoop(
            model, registry=registry, config=AgentConfig(), context_manager=ContextManager()
        ).run("核对依赖错误和对应的调用链。")
    assert result.final_answer == "payment 的 POST /payments 记录了 dependency_timeout"
    assert hosts == ["metrics.invalid", "logs.invalid", "traces.invalid"]
    assert result.stats.tool_execution_count == result.tool_call_count == 3
    assert result.model_call_count == 4 and model.histories[-1] == result.messages[:-1]
    assert len(pools) == 3 and all(pool.is_closed for pool in pools)
