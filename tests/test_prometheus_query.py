"""离线检查 PromQL 请求、时间归一化、参数边界和模型纠错。"""

from collections.abc import Iterator, Sequence
from datetime import datetime, timedelta, timezone
from unittest.mock import Mock

import httpx
import pytest
from pydantic import JsonValue, ValidationError

from microsre.agent.loop import AgentLoop
from microsre.agent.messages import Message, ToolCall
from microsre.config import AgentConfig
from microsre.context.manager import ContextManager
from microsre.tools.prometheus.client import PrometheusClient
from microsre.tools.prometheus.tools import QueryPrometheus, QueryPrometheusParams
from microsre.tools.registry import ToolRegistry
from tests.fakes import FakeLLM

_BASE = "https://metrics.invalid/private-marker/proxy"
_NOW = datetime(2026, 12, 27, 1, 2, 3, tzinfo=timezone(timedelta(hours=8)))


def call(query: str = "up", **args: JsonValue) -> ToolCall:
    """构造模型请求，保留原始表达式和时间格式。"""
    return ToolCall(tool_call_id="q", name="query_prometheus", arguments={"query": query, **args})


@pytest.fixture
def requests() -> list[httpx.Request]:
    """仅保存本用例实际发出的 HTTP 请求。"""
    return []


@pytest.fixture
def registry(requests: list[httpx.Request]) -> Iterator[ToolRegistry]:
    """提供固定 UTC 偏移和不同于默认值的工具时限。"""

    def send(request: httpx.Request) -> httpx.Response:
        """使用成功空向量或矩阵，便于单独核对请求元数据。"""
        requests.append(request)
        kind = "matrix" if request.url.path.endswith("query_range") else "vector"
        return httpx.Response(
            200, json={"status": "success", "data": {"resultType": kind, "result": []}}
        )

    with PrometheusClient(_BASE, transport=httpx.MockTransport(send)) as client:

        class ShortQuery(QueryPrometheus):
            """超时由工具实现提供，模型无法覆盖。"""

            timeout_seconds = 2.75

        yield ToolRegistry([ShortQuery(client, clock=lambda: _NOW)])


@pytest.mark.parametrize(
    ("arguments", "expected"),
    [
        ({}, {"time": "2026-12-26T17:02:03Z"}),
        ({"time": None}, {"time": "2026-12-26T17:02:03Z"}),
        ({"time": "2026-12-26T19:03:00-05:00"}, {"time": "2026-12-27T00:03:00Z"}),
        (
            {"window_minutes": 60},
            {"start": "2026-12-26T16:02:03Z", "end": "2026-12-26T17:02:03Z", "step_seconds": 15},
        ),
        (
            {
                "start": "2026-12-27T08:00:00+08:00",
                "end": "2026-12-27T00:24:55.500Z",
                "step_seconds": 5,
                "limit": 50,
            },
            {
                "start": "2026-12-27T00:00:00Z",
                "end": "2026-12-27T00:24:55.500000Z",
                "step_seconds": 5,
            },
        ),
        (
            {"start": "2026-12-27T00:00:00Z", "end": "2026-12-27T01:00:00Z"},
            {"start": "2026-12-27T00:00:00Z", "end": "2026-12-27T01:00:00Z", "step_seconds": 15},
        ),
    ],
)
def test_request(
    registry: ToolRegistry,
    requests: list[httpx.Request],
    arguments: dict[str, JsonValue],
    expected: dict[str, JsonValue],
) -> None:
    """实际表达式、UTC 时间、步长和服务端参数必须与回填内容一致。"""
    expression = 'sum by (app) (rate(total{app=~"网关|a\\\\.b",note="A+B & 10%#?"}[5m]))\n+ 1'
    query = call(expression, **arguments)
    reply = registry.execute(query)
    assert query.arguments == {"query": expression, **arguments}
    assert reply.status == "success" and isinstance(reply.result, dict)
    (request,) = requests
    endpoint = "query_range" if "start" in expected else "query"
    assert (
        request.method == "GET" and request.url.path == f"/private-marker/proxy/api/v1/{endpoint}"
    )
    assert request.url.host == "metrics.invalid" and request.content == b""
    params = {("step" if key == "step_seconds" else key): str(v) for key, v in expected.items()}
    params.update(query=expression, limit="51" if arguments.get("limit") else "11", timeout="2.75")
    assert dict(request.url.params) == params
    assert set(request.extensions["timeout"].values()) == {2.75}
    assert {k: reply.result[k] for k in expected} == expected
    assert ("time" in reply.result) == ("start" not in expected)
    assert not reply.result["truncated"] and reply.result["count"] == 0


def _period(**overrides: JsonValue) -> dict[str, JsonValue]:
    """在一小时的合法查询范围上分别构造冲突或越界参数。"""
    return {
        "query": "up",
        "start": "2026-12-27T00:00:00Z",
        "end": "2026-12-27T01:00:00Z",
        **overrides,
    }


@pytest.mark.parametrize(
    "args",
    [
        {},
        {"query": ""},
        {"query": "  \n "},
        {"query": "x" * 4097},
        {"query": 1},
        *[
            {"query": "up", key: value}
            for key, value in [
                ("time", 123),
                ("time", "2026-12-27"),
                ("time", "2026-12-27 12:00:00Z"),
                ("time", "2026-12-27T00:00:00"),
                ("time", "2026-12-27T01:02:03+01:60"),
                ("time", "2026-02-30T00:00:00Z"),
                ("time", "0001-01-01T01:00:00+08:00"),
                ("start", "2026-12-27T00:00:00Z"),
                ("end", "2026-12-27T00:01:00Z"),
                ("step_seconds", 5),
                ("window_minutes", 0),
                ("window_minutes", 61),
                ("window_minutes", True),
                ("window_minutes", 1.5),
                ("limit", "1"),
                ("limit", True),
                ("limit", 0),
                ("limit", 51),
                ("url", _BASE),
                ("path", "/write"),
                ("headers", {"Authorization": "private-marker"}),
                ("timeout_seconds", 1),
                ("timeout", 10),
            ]
        ],
        {"query": "up", "window_minutes": 5, "step_seconds": 4},
        {"query": "up", "window_minutes": 5, "step_seconds": True},
        {"query": "up", "window_minutes": 5, "time": "2026-12-27T00:01:00Z"},
        {"query": "up", "time": "2026-12-27T00:01:00Z", "step_seconds": 10},
        _period(time="2026-12-27T00:00:00Z"),
        _period(window_minutes=5),
        _period(end="2026-12-27T01:00:00.001Z"),
        _period(end="2026-12-27T08:00:00+08:00"),
        _period(end="2026-12-26T23:59:59Z"),
    ],
)
def test_invalid_arguments(
    registry: ToolRegistry, requests: list[httpx.Request], args: dict[str, JsonValue]
) -> None:
    """无效请求在进入工具前被拒绝，地址或凭据不进入异常提示。"""
    result = registry.execute(ToolCall(tool_call_id="bad", name="query_prometheus", arguments=args))
    assert result.error_code == "invalid_arguments" and result.tool_call_id == "bad"
    assert "private-marker" not in str(result.error)
    assert requests == []


def test_point_limit_is_inclusive(registry: ToolRegistry, requests: list[httpx.Request]) -> None:
    """25 分钟按 5 秒划分有 301 个点，缩短 5 秒或增大步长即可执行。"""
    start = "2026-12-27T00:00:00Z"
    with pytest.raises(ValidationError, match="300.*step_seconds"):
        QueryPrometheusParams(query="up", window_minutes=25, step_seconds=5)
    for query in [
        call(window_minutes=25, step_seconds=5),
        call(start=start, end="2026-12-27T00:25:00Z", step_seconds=5),
    ]:
        result = registry.execute(query)
        assert result.error_code == "invalid_arguments"
        assert result.error and "300" in result.error and "step_seconds" in result.error
    assert not requests
    assert (
        registry.execute(call(start=start, end="2026-12-27T00:24:55Z", step_seconds=5)).status
        == "success"
    )
    assert registry.execute(call(window_minutes=25, step_seconds=6)).status == "success"
    assert len(requests) == 2


def test_clock_read_once_per_execution() -> None:
    """相对窗口在执行时取值，补齐默认值后仍按原始相对窗口跨轮判重。"""

    def send(request: httpx.Request) -> httpx.Response:
        """无需访问真实服务。"""
        return httpx.Response(
            200, json={"status": "success", "data": {"resultType": "matrix", "result": []}}
        )

    clock = Mock(side_effect=[_NOW + timedelta(seconds=i) for i in range(3)])
    with PrometheusClient(_BASE, transport=httpx.MockTransport(send)) as client:
        tool = QueryPrometheus(client, clock=clock)
        registry = ToolRegistry([tool])
        registry.get_definitions()
        clock.assert_not_called()
        for i in range(3):
            reply = registry.execute(call(window_minutes=1))
            assert isinstance(reply.result, dict)
            assert reply.result["end"] == f"2026-12-26T17:02:0{3 + i}Z"
            assert reply.result["start"] == f"2026-12-26T17:01:0{3 + i}Z"
        repeated = registry.execute(call(window_minutes=1, step_seconds=15, limit=10))
        assert repeated.error_code == "duplicate_call" and clock.call_count == 3
        value = tool.execute({"query": "x" * 4096, "time": "2026-01-01T00:00:00Z"})
        assert isinstance(value, dict) and value["time"] == "2026-01-01T00:00:00Z"
        assert clock.call_count == 3


@pytest.mark.parametrize(
    ("status", "kind", "message", "code", "hint"),
    [
        (400, "bad_data", "parse error", "invalid_arguments", "语法"),
        (422, "execution", "expected type range vector", "invalid_arguments", "类型"),
        (400, "bad_data", "invalid expression type", "invalid_arguments", "范围查询"),
        (400, "invalid_argument", "invalid parameter", "invalid_arguments", "参数"),
        (503, "timeout", "deadline", "tool_timeout", "超时"),
        (504, "internal", "gateway", "tool_timeout", "超时"),
        (500, "internal", "backend", "execution_error", "PrometheusAPIError"),
        (422, "execution", "storage failure", "execution_error", "PrometheusAPIError"),
    ],
)
def test_query_error_mapping(status: int, kind: str, message: str, code: str, hint: str) -> None:
    """模型只收到本地提示；同一失败请求不会重试。"""

    def send(request: httpx.Request) -> httpx.Response:
        """把潜在敏感内容放入服务器正文，验证不会透传。"""
        return httpx.Response(
            status, json={"status": "error", "errorType": kind, "error": message + " " + _BASE}
        )

    respond = Mock(side_effect=send)
    with PrometheusClient(_BASE, transport=httpx.MockTransport(respond)) as client:
        result = ToolRegistry([QueryPrometheus(client)]).execute(call(window_minutes=2))
    respond.assert_called_once()
    assert result.error_code == code and result.error and hint in result.error
    assert "private-marker" not in result.error and "metrics.invalid" not in result.error


@pytest.mark.parametrize(
    ("failure", "code", "hint"),
    [
        (httpx.ReadTimeout(_BASE), "tool_timeout", "超时"),
        (httpx.ConnectError(_BASE), "execution_error", "ConnectionError"),
        (
            httpx.Response(302, headers={"Location": _BASE}),
            "execution_error",
            "PrometheusHTTPError",
        ),
        (httpx.Response(502, text=_BASE), "execution_error", "PrometheusHTTPError"),
        (httpx.Response(200, text=_BASE), "execution_error", "PrometheusResponseError"),
    ],
)
def test_transport_failure(
    failure: httpx.RequestError | httpx.Response, code: str, hint: str
) -> None:
    """即时查询遇到连接、HTTP 或解码错误时不重试、不跟随跳转、不返回原文。"""
    respond = (
        Mock(side_effect=failure) if isinstance(failure, Exception) else Mock(return_value=failure)
    )
    with PrometheusClient(_BASE, transport=httpx.MockTransport(respond)) as client:
        result = ToolRegistry([QueryPrometheus(client)]).execute(call())
    respond.assert_called_once()
    assert result.error_code == code and result.error and hint in result.error
    assert "private-marker" not in result.error and "metrics.invalid" not in result.error


def test_model_corrects_query_using_safe_hint() -> None:
    """模型收到语法提示后自主修正，重放错误请求或隐去失败均会使断言失败。"""
    queries: list[str] = []

    def send(request: httpx.Request) -> httpx.Response:
        """首次请求返回带敏感上下文的服务端错误，修正后返回标量。"""
        queries.append(request.url.params["query"])
        if len(queries) == 1:
            return httpx.Response(
                400,
                json={"status": "error", "errorType": "bad_data", "error": "parse error: " + _BASE},
            )
        return httpx.Response(
            200, json={"status": "success", "data": {"resultType": "scalar", "result": [10, "2"]}}
        )

    def correct(history: Sequence[Message]) -> Message:
        """根据配对的错误反馈决定下一次查询。"""
        failure = history[-1].tool_result
        assert failure and failure.tool_call_id == "q" and failure.error_code == "invalid_arguments"
        assert failure.error and "语法" in failure.error and "private-marker" not in str(history)
        return Message(
            role="assistant",
            tool_calls=[
                ToolCall(tool_call_id="fix", name="query_prometheus", arguments={"query": "1 + 1"})
            ],
        )

    model = FakeLLM(
        Message(role="assistant", tool_calls=[call("1 +")]),
        correct,
        Message(role="assistant", content="结果为 2"),
    )
    with PrometheusClient(_BASE, transport=httpx.MockTransport(send)) as client:
        result = AgentLoop(
            model,
            registry=ToolRegistry([QueryPrometheus(client)]),
            config=AgentConfig(),
            context_manager=ContextManager(),
        ).run("计算表达式")
    assert queries == ["1 +", "1 + 1"] and result.stats.retry_count == 0
    fixed = model.histories[2][-1].tool_result
    assert fixed and fixed.tool_call_id == "fix" and isinstance(fixed.result, dict)
    assert fixed.result["data"] == [10, "2"] and result.stats.tool_execution_count == 2
