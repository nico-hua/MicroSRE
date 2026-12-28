"""通过注册器离线核对 Loki 请求、日志证据、聚合样本及错误边界。"""

import json
from datetime import datetime, timedelta, timezone
from typing import Any
from unittest.mock import Mock

import httpx
import pytest
from pydantic import JsonValue

from microsre.agent.messages import ToolCall, ToolResult
from microsre.tools.loki.client import LokiClient
from microsre.tools.loki.tools import QueryLoki
from microsre.tools.registry import ToolRegistry, ToolRunState

_URL = "https://logs.invalid/private-marker/proxy"
_NOW = datetime(2026, 1, 1, 8, 0, 0, tzinfo=timezone(timedelta(hours=8)))
_QUERY = '{app=~"网关|worker"} |= "A+B & 10%#?"'
_NS = 1767225599000000000


def call(**args: JsonValue) -> ToolCall:
    """保留模型原始表达式，允许用例覆盖任意参数。"""
    return ToolCall(tool_call_id="logs", name="query_loki", arguments={"query": _QUERY, **args})


def response(kind: str, rows: object) -> httpx.Response:
    """模拟 Loki 的成功响应，附带不应回填的服务端统计信息。"""
    data = {"resultType": kind, "result": rows, "stats": {"note": "private-marker"}}
    return httpx.Response(200, json={"status": "success", "data": data})


def execute(reply: httpx.Response | httpx.RequestError, **args: JsonValue) -> ToolResult:
    """每个请求只允许访问一次离线传输层，失败时同样检查配对和脱敏。"""
    send = Mock(side_effect=[reply])
    with LokiClient(_URL, transport=httpx.MockTransport(send)) as client:
        registry = ToolRegistry([QueryLoki(client, clock=lambda: _NOW)])
        result = registry.execute(call(**args))
    send.assert_called_once()
    assert result.tool_call_id == "logs"
    assert "private-marker" not in str(result) and "logs.invalid" not in str(result)
    return result


def success(kind: str, rows: object, **args: JsonValue) -> dict[str, Any]:
    """按实际回填的紧凑 JSON 检查每次查询的字节上限和公共字段。"""
    reply = execute(response(kind, rows), **args)
    assert reply.status == "success" and isinstance(reply.result, dict)
    result = reply.result
    assert result["source"] == "loki" and result["result_type"] == kind
    assert isinstance(result["data"], list) and result["count"] == len(result["data"])
    assert isinstance(result["truncated"], bool)
    encoded = json.dumps(result, ensure_ascii=False, allow_nan=False, separators=(",", ":"))
    assert len(encoded.encode("utf-8")) <= 16 * 1024
    return result


def test_request_defaults_and_normalized_duplicates() -> None:
    """排队和判重均不读取时钟，省略默认值与显式填写算同一查询。"""
    state = ToolRunState()
    clock = Mock(side_effect=[_NOW + timedelta(seconds=i) for i in range(3)])
    send = Mock(side_effect=[response("streams", []) for _ in range(3)])
    with LokiClient(_URL, transport=httpx.MockTransport(send)) as client:
        registry = ToolRegistry([QueryLoki(client, clock=clock)])
        registry.get_definitions()
        clock.assert_not_called()
        original = call()
        for i in range(3):
            reply = registry.execute(original, state=state)
            result = reply.result
            assert isinstance(result, dict) and result["count"] == 0 and not result["truncated"]
            assert result["start"] == f"2025-12-31T23:55:0{i}Z"
            assert result["end"] == f"2026-01-01T00:00:0{i}Z"
            request = send.call_args.args[0]
            assert request.method == "GET" and request.content == b""
            assert request.url.host == "logs.invalid"
            assert request.url.path == "/private-marker/proxy/loki/api/v1/query_range"
            assert request.headers["accept-encoding"] == "identity"
            assert set(request.extensions["timeout"].values()) == {30.0}
            assert dict(request.url.params) == {
                "query": _QUERY,
                "start": result["start"],
                "end": result["end"],
                "limit": "21",
                "direction": "backward",
                "step": "15",
            }
        assert original.arguments == {"query": _QUERY}
        explicit = call(window_minutes=5, step_seconds=15, limit=20, direction="backward")
        assert registry.execute(explicit, state=state).error_code == "duplicate_call"
        assert clock.call_count == send.call_count == 3


def test_absolute_window_and_timeout() -> None:
    """绝对时间归一化到 UTC，完整一小时的日志查询不受聚合点数限制。"""

    class ShortQuery(QueryLoki):
        """自定义工具超时应传递给 HTTPX。"""

        timeout_seconds = 2.5

    send = Mock(return_value=response("streams", []))
    clock = Mock(side_effect=AssertionError)
    request = call(
        query="x" * 4096,
        start="2026-01-01T08:00:00+08:00",
        end="2025-12-31T20:00:00-05:00",
        step_seconds=5,
        direction="forward",
        limit=100,
    )
    with LokiClient(_URL, transport=httpx.MockTransport(send)) as client:
        result = ToolRegistry([ShortQuery(client, clock=clock)]).execute(request).result
    clock.assert_not_called()
    assert isinstance(result, dict)
    actual = send.call_args.args[0]
    assert actual.url.params["start"] == result["start"] == "2026-01-01T00:00:00Z"
    assert actual.url.params["end"] == result["end"] == "2026-01-01T01:00:00Z"
    assert actual.url.params["direction"] == "forward"
    assert actual.url.params["limit"] == "101" and actual.url.params["step"] == "5"
    assert set(actual.extensions["timeout"].values()) == {2.5}


@pytest.mark.parametrize(
    "args",
    [
        {},
        {"query": " \n "},
        {"query": "x" * 4097},
        {"query": 1},
        {"start": "2026-01-01T00:00:00Z"},
        {"end": "2026-01-01T00:00:00Z"},
        {"start": "2026-01-01T00:00:00", "end": "2026-01-01T00:01:00Z"},
        {"start": "2026-01-01T00:00:00Z", "end": "2026-01-01T08:00:00+08:00"},
        {"start": "2026-01-01T00:01:00Z", "end": "2026-01-01T00:00:00Z"},
        {"start": "2026-01-01T00:00:00Z", "end": "2026-01-01T01:00:00.001Z"},
        {"start": "2026-01-01T00:00:00Z", "end": "2026-01-01T00:01:00Z", "window_minutes": 1},
        {"window_minutes": 0},
        {"window_minutes": 61},
        {"window_minutes": True},
        {"step_seconds": 4},
        {"step_seconds": 5.5},
        {"limit": 0},
        {"limit": 101},
        {"limit": "30"},
        {"direction": "sideways"},
        {"url": _URL},
        {"path": "/write"},
        {"headers": {"Authorization": "private-marker"}},
        {"timeout_seconds": 10},
    ],
)
def test_invalid_arguments(args: dict[str, JsonValue]) -> None:
    """参数和连接选项错误须在发起请求前返回，拒绝类型强制转换。"""
    send = Mock(side_effect=AssertionError)
    request = call(**args) if args else ToolCall(tool_call_id="missing", name="query_loki")
    with LokiClient(_URL, transport=httpx.MockTransport(send)) as client:
        result = ToolRegistry([QueryLoki(client)]).execute(request)
    assert result.error_code == "invalid_arguments" and "private-marker" not in str(result)
    send.assert_not_called()


@pytest.mark.parametrize("direction", ["backward", "forward"])
@pytest.mark.parametrize("limit", [2, 4])
def test_merge_streams_before_limiting(direction: str, limit: int) -> None:
    """秒级浮点无法区分这些相差一纳秒的日志，全局排序后才取前几条。"""
    rows = [
        {
            "stream": {"zone": zone},
            "values": [[str(_NS + i), f"事件 {i}"] for i in indices],
        }
        for zone, indices in (("A", [2, 0]), ("B", [1, 3]))
    ]
    result = success("streams", rows, direction=direction, limit=limit)
    order = [0, 1, 2, 3] if direction == "forward" else [3, 2, 1, 0]
    assert result["truncated"] is (limit < 4)
    assert result["data"] == [
        {"timestamp_ns": str(_NS + i), "labels": {"zone": "AB"[i % 2]}, "line": f"事件 {i}"}
        for i in order[:limit]
    ]


def test_redact_logs_labels_and_metadata() -> None:
    """结构化数组、纯文本、标签及附加元数据均须脱敏，保留跨服务关联字段。"""
    line = {
        "trace_id": "a" * 32,
        "request_id": "case-1",
        "events": [{"password": "private-marker", "code": 503}],
        "url": "https://user:private-marker@example.invalid",
    }
    rows = [
        {
            "stream": {"job": "api", "api_key": "private-marker"},
            "values": [
                [str(_NS), json.dumps(line), {"token": "private-marker", "zone": "A"}],
                [str(_NS - 1), "拒绝访问 Authorization: Bearer private-marker"],
            ],
        }
    ]
    structured, plain = success("streams", rows)["data"]
    assert structured["metadata"]["zone"] == "A" and structured["labels"]["job"] == "api"
    assert structured["line"]["events"][0]["code"] == 503
    for key in ("trace_id", "request_id"):
        assert structured["line"][key] == line[key]
    assert plain["line"].startswith("拒绝访问")


def test_unusual_log_lines_are_isolated_and_redacted() -> None:
    """异常数字、损坏的 JSON 和多段凭据不能破坏同一批次的正常记录。"""
    lines = [
        "请求完成",
        '{"duration": NaN, "peak": 1e500, "auth": "private-marker", "author": "agent"}',
        '{"credentials": {"user": "private-marker"}, "request_id": "case-2"}',
        "Authorization=ApiKey private-marker",
        "Cookie=a=one; b=private-marker",
        '{"password": "private-marker",',
        "7" * 4400,
    ]
    rows = [{"stream": {}, "values": [[str(_NS + i), line] for i, line in enumerate(lines)]}]
    data = success("streams", rows, direction="forward")["data"]
    assert len(data) == len(lines) and data[0]["line"] == lines[0]
    assert data[1]["line"]["duration"] == "NaN" and data[1]["line"]["peak"] == "1e500"
    assert data[1]["line"]["author"] == "agent"
    assert data[2]["line"]["request_id"] == "case-2"
    assert data[-1]["line"] == lines[-1]


def test_direct_call_resolves_defaults_without_registry() -> None:
    """直接按 Tool 接口调用时也校验参数，连接关闭后结果仍可独立使用。"""
    send = Mock(return_value=response("streams", []))
    with LokiClient(_URL, transport=httpx.MockTransport(send)) as client:
        result = QueryLoki(client, clock=lambda: _NOW).execute({"query": _QUERY})
    assert isinstance(result, dict) and result["start"] == "2025-12-31T23:55:00Z"
    assert send.call_args.args[0].url.params["limit"] == "21"


@pytest.mark.parametrize("size", [3000, 6000])
def test_utf8_limit_keeps_whole_lines(size: int) -> None:
    """中文日志按 UTF-8 字节限制，即使第一条也放不下仍需标记截断。"""
    text = "界" * size
    rows = [{"stream": {}, "values": [[str(_NS - i), text] for i in range(2)]}]
    result = success("streams", rows)
    assert result["truncated"]
    assert [entry["line"] for entry in result["data"]] == ([text] if size == 3000 else [])


@pytest.mark.parametrize("size", [0, 1, 3])
def test_matrix_limit_applies_to_series(size: int) -> None:
    """聚合响应忽略服务端日志条数限制，序列和特殊数值须在本地正确处理。"""
    base = int(_NOW.timestamp()) - 30
    points = [[base, "0"], [base + 5, "NaN"], [base + 10, "+Inf"], [base + 15.25, "-Inf"]]
    series = [{"metric": {"id": str(i)}, "values": points} for i in range(size)]
    result = success("matrix", series, query='sum(rate({job="api"}[1m]))', limit=1)
    assert result["data"] == series[:1] and result["truncated"] is (size > 1)


def test_matrix_filters_aligned_points_before_series_limit() -> None:
    """Loki 可能向两端扩展聚合求值区间，纯窗外序列不应挤占返回名额。"""
    start = int(_NOW.timestamp()) - 59
    end = start + 59
    inside = [[start, "0"], [start + 15.25, "1"], [end, "2"]]
    series = [
        {"metric": {"id": "old"}, "values": [[start - 1, "93"]]},
        {"metric": {"id": "ok"}, "values": [[start - 1, "1"], *inside, [end + 1, "3"]]},
        {"metric": {"id": "late"}, "values": [[end + 1, "4"]]},
    ]
    result = success(
        "matrix",
        series,
        start="2025-12-31T23:59:01Z",
        end="2026-01-01T00:00:00Z",
        limit=1,
    )
    assert result["data"] == [{"metric": {"id": "ok"}, "values": inside}]
    assert result["count"] == 1 and not result["truncated"]


@pytest.mark.parametrize("value", ["1", "0." + "2" * 65])
def test_matrix_caps_samples_and_bytes(value: str) -> None:
    """分别触发每序列点数限制和总字节限制，保留完整样本对且遮盖敏感标签。"""
    points = [[int(_NOW.timestamp()) - 3600 + i * 5, value] for i in range(301)]
    series = [{"metric": {"token": "private-marker", "id": "A"}, "values": points}]
    result = success("matrix", series, window_minutes=60, step_seconds=5)
    (item,) = result["data"]
    assert result["truncated"] and item["metric"]["id"] == "A"
    kept = item["values"]
    assert kept == points[: len(kept)]
    if value == "1":
        assert len(kept) == 300
    else:
        assert 0 < len(kept) < 300


@pytest.mark.parametrize(
    ("reply", "code"),
    [
        (httpx.ReadTimeout(_URL), "tool_timeout"),
        (httpx.Response(504, text=_URL), "tool_timeout"),
        (
            httpx.Response(503, json={"status": "error", "errorType": "timeout", "error": _URL}),
            "tool_timeout",
        ),
        (httpx.Response(400, text="parse error at line 1, col 1: " + _URL), "invalid_arguments"),
        (httpx.Response(422, json={"error": "syntax error " + _URL}), "invalid_arguments"),
        (httpx.Response(503, text="context deadline exceeded " + _URL), "tool_timeout"),
        (httpx.Response(200, json={"status": "error", "errorType": "timeout"}), "tool_timeout"),
        (httpx.Response(200, json={"status": "error", "errorType": "internal"}), "execution_error"),
        (httpx.Response(400, text="unclassified " + _URL), "execution_error"),
        (httpx.Response(502, json=[]), "execution_error"),
        (httpx.Response(200, json={}), "execution_error"),
        (
            httpx.Response(
                400,
                json={"status": "error", "errorType": "bad_data", "error": "parse error: " + _URL},
            ),
            "invalid_arguments",
        ),
        (httpx.ConnectError(_URL), "execution_error"),
        (httpx.Response(302, headers={"Location": _URL}), "execution_error"),
        (httpx.Response(403, text=_URL), "execution_error"),
        (httpx.Response(500, text=_URL), "execution_error"),
        (httpx.Response(200, text=_URL), "execution_error"),
        (httpx.Response(200, json={"status": "success", "data": None}), "execution_error"),
        (response("vector", []), "execution_error"),
        (response("streams", [{"stream": {"job": 1}, "values": []}]), "execution_error"),
        (response("streams", [{"stream": {}, "values": {}}]), "execution_error"),
        (response("streams", [{"stream": {}, "values": [["1", "log", 3]]}]), "execution_error"),
        (response("streams", [{"stream": {}, "values": [[str(2**63), "log"]]}]), "execution_error"),
        (response("streams", [{"stream": {}, "values": [["bad", _URL]]}]), "execution_error"),
        (response("streams", [{"stream": {}, "values": [["1", 2]]}]), "execution_error"),
        (response("matrix", [{"metric": {}, "values": [[1, 2]]}]), "execution_error"),
        (response("streams", [{"stream": {}, "values": [["1", "x" * 2**20]]}]), "execution_error"),
    ],
)
def test_safe_failures(reply: httpx.RequestError | httpx.Response, code: str) -> None:
    """HTTP、协议、大小及语法错误不得被当作空数据，也不能回显服务端原文。"""
    result = execute(reply)
    assert result.status == "error" and result.error_code == code and result.result is None
