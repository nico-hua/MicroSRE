"""离线核对 Tempo 查询请求、OTLP 标识、调用树、错误分类与结果边界。"""

import base64
import json
from datetime import datetime, timedelta, timezone
from typing import Any
from unittest.mock import Mock

import httpx
import pytest
from pydantic import JsonValue

from microsre.agent.messages import ToolCall, ToolResult
from microsre.tools.registry import ToolRegistry, ToolRunState
from microsre.tools.tempo.client import TempoClient
from microsre.tools.tempo.tools import GetTrace, SearchTraces

_URL = "https://traces.invalid/private-marker/proxy"
_TRACE = "00112233445566778899aabbccddeeff"
_NOW = datetime(2026, 1, 1, 8, tzinfo=timezone(timedelta(hours=8)))
_NS = 1767225599000000001
_QUERY = '{ resource.service.name = "支付 A+B & 10%#?" && status = error }'


def search(**args: JsonValue) -> ToolCall:
    """构造查询，允许覆盖默认表达式。"""
    return ToolCall(tool_call_id="s", name="search_traces", arguments={"query": _QUERY, **args})


def detail(trace_id: JsonValue = _TRACE, **args: JsonValue) -> ToolCall:
    """构造按唯一标识查询详情的请求。"""
    return ToolCall(tool_call_id="d", name="get_trace", arguments={"trace_id": trace_id, **args})


def execute(call: ToolCall, response: httpx.Response | httpx.RequestError) -> ToolResult:
    """走注册器完整路径，禁止重放或返回私有请求地址和响应正文。"""
    send = Mock(side_effect=[response])
    with TempoClient(_URL, transport=httpx.MockTransport(send)) as client:
        registry = ToolRegistry([GetTrace(client), SearchTraces(client, clock=lambda: _NOW)])
        result = registry.execute(call)
    send.assert_called_once()
    request = send.call_args.args[0]
    assert request.method == "GET" and request.url.host == "traces.invalid"
    assert request.headers["accept"] == "application/json" and not request.content
    assert set(request.extensions["timeout"].values()) == {30.0}
    if call.name == "get_trace":
        assert request.url.path == f"/private-marker/proxy/api/traces/{_TRACE}"
        assert not request.url.query
    assert result.tool_call_id == call.tool_call_id
    assert "private-marker" not in str(result) and "traces.invalid" not in str(result)
    return result


def success(call: ToolCall, payload: object) -> dict[str, Any]:
    """核对公共结果字段，并按紧凑 UTF-8 JSON 实测回填大小。"""
    result = execute(call, httpx.Response(200, json=payload))
    assert result.status == "success" and isinstance(result.result, dict)
    value = result.result
    assert value["source"] == "tempo"
    assert value["result_type"] == ("traces" if call.name == "search_traces" else "trace")
    assert isinstance(value["data"], list) and value["count"] == len(value["data"])
    assert isinstance(value["truncated"], bool)
    encoded = json.dumps(value, ensure_ascii=False, allow_nan=False, separators=(",", ":"))
    assert len(encoded.encode()) <= 16 * 1024
    return value


def test_search_window_and_deduplication() -> None:
    """相对窗口执行时取值，默认参数和显式等价参数跨轮判重。"""
    state = ToolRunState()
    send = Mock(side_effect=[httpx.Response(200, json={"traces": []}) for _ in range(3)])
    clock = Mock(side_effect=[_NOW + timedelta(seconds=i) for i in range(3)])
    with TempoClient(_URL, transport=httpx.MockTransport(send)) as client:
        registry = ToolRegistry([SearchTraces(client, clock=clock)])
        registry.get_definitions()
        clock.assert_not_called()
        for i in range(3):
            result = registry.execute(search(), state=state).result
            assert isinstance(result, dict) and not result["truncated"] and result["count"] == 0
            assert result["start"] == f"2025-12-31T23:55:0{i}Z"
            assert result["end"] == f"2026-01-01T00:00:0{i}Z"
            request = send.call_args.args[0]
            assert request.url.path == "/private-marker/proxy/api/search"
            assert dict(request.url.params) == {
                "q": _QUERY,
                "start": str(1767225300 + i),
                "end": str(1767225600 + i),
                "limit": "11",
            }
        assert (
            registry.execute(search(window_minutes=5, limit=10), state=state).error_code
            == "duplicate_call"
        )
        assert send.call_count == clock.call_count == 3


def test_absolute_window_and_timeout() -> None:
    """给定带偏移的完整一小时，秒级边界来自输入，超时来自本地工具。"""

    class ShortSearch(SearchTraces):
        """自定义超时独立于模型参数。"""

        timeout_seconds = 2.5

    send = Mock(return_value=httpx.Response(200, json={"traces": []}))
    clock = Mock(side_effect=AssertionError)
    call = search(
        query="x" * 4096,
        start="2026-01-01T07:00:00+08:00",
        end="2025-12-31T19:00:00-05:00",
        limit=50,
    )
    with TempoClient(_URL, transport=httpx.MockTransport(send)) as client:
        value = ToolRegistry([ShortSearch(client, clock=clock)]).execute(call).result
    clock.assert_not_called()
    assert isinstance(value, dict) and value["start"] == "2025-12-31T23:00:00Z"
    assert value["end"] == "2026-01-01T00:00:00Z"
    request = send.call_args.args[0]
    assert dict(request.url.params) == {
        "q": "x" * 4096,
        "start": "1767222000",
        "end": "1767225600",
        "limit": "51",
    }
    assert set(request.extensions["timeout"].values()) == {2.5}


@pytest.mark.parametrize(
    "call",
    [
        search(query=" \n"),
        search(query="x" * 4097),
        search(query=1),
        search(window_minutes=True),
        search(window_minutes=0),
        search(window_minutes=61),
        search(limit=0),
        search(limit=51),
        search(limit="5"),
        search(limit=True),
        search(start="2026-01-01T00:00:00Z"),
        search(end="2026-01-01T00:00:00Z"),
        search(start="2026-01-01T00:00:00", end="2026-01-01T00:05:00Z"),
        search(start="2026-01-01T00:00:00Z", end="2026-01-01T01:00:00.001Z"),
        search(start="2026-01-01T00:00:00Z", end="2026-01-01T08:00:00+08:00"),
        search(start="2026-01-01T00:00:00Z", end="2026-01-01T00:01:00Z", window_minutes=1),
        search(url=_URL),
        search(timeout_seconds=1),
        detail(path="/private-marker"),
        detail("0" * 32),
        detail("a" * 31),
        detail("a" * 33),
        detail("g" * 32),
        detail(123),
        detail("../api/search"),
        detail(_TRACE + "?q=private-marker"),
    ],
)
def test_reject_before_request(call: ToolCall) -> None:
    """拒绝不完整、越界和可篡改请求连接的参数，校验失败不发请求。"""
    send = Mock(side_effect=AssertionError)
    with TempoClient(_URL, transport=httpx.MockTransport(send)) as client:
        result = ToolRegistry([GetTrace(client), SearchTraces(client)]).execute(call)
    assert result.error_code == "invalid_arguments" and "private-marker" not in str(result)
    send.assert_not_called()


def summary(number: int) -> dict[str, Any]:
    """构造一条包含匹配 Span 的搜索摘要，混入不能直接返回的调试数据。"""
    match = {
        "spanID": "000000000000000A",
        "name": "GET /items",
        "startTimeUnixNano": str(_NS),
        "durationNanos": "1500000",
        "attributes": [{"key": "sql", "value": {"stringValue": _URL}}],
    }
    return {
        "traceID": f"{number:032X}",
        "rootServiceName": "api",
        "rootTraceName": "GET /items",
        "startTimeUnixNano": str(_NS),
        "durationMs": 2,
        "spanSets": [{"matched": 1, "spans": [match]}],
    }


@pytest.mark.parametrize("size", [1, 2])
def test_search_summary(size: int) -> None:
    """区分恰好满页和多出一项，保留首条摘要和匹配 Span 的准确单位。"""
    result = success(search(limit=1), {"traces": [summary(i + 10) for i in range(size)]})
    assert result["truncated"] is (size > 1)
    (trace,) = result["data"]
    assert trace["trace_id"] == "0" * 31 + "a"
    assert trace["root_service"] == "api" and trace["root_name"] == "GET /items"
    assert trace["start_time_ns"] == str(_NS) and trace["duration_ms"] == 2
    (match,) = trace["matched_spans"]
    assert match["span_id"] == "0" * 15 + "a" and match["duration_ms"] == 1.5
    assert match["name"] == "GET /items" and match["start_time_ns"] == str(_NS)


def test_search_byte_limit_preserves_complete_summaries() -> None:
    """服务端返回量未超条数上限，但多字节名称让本地结果无法完整容纳。"""
    entries = [summary(i + 1) | {"rootTraceName": "任务" * 40} for i in range(50)]
    result = success(search(limit=50), {"traces": entries})
    assert result["truncated"] and 0 < result["count"] < 50
    for item in result["data"]:
        assert item["root_name"] == "任务" * 40 and len(item["matched_spans"]) == 1


def base64_id(hex_id: str) -> str:
    """模拟 Tempo 详情接口对定长字节标识的 Base64 编码。"""
    return base64.b64encode(bytes.fromhex(hex_id)).decode()


def span(number: int, parent: int | None = None, **overrides: Any) -> dict[str, Any]:
    """生成起点相差一纳秒的 Span，避免浮点时间排序恰好通过。"""
    row = {
        "traceId": base64_id(_TRACE),
        "spanId": base64_id(f"{number:016x}"),
        "name": f"operation-{number}",
        "kind": "SPAN_KIND_SERVER",
        "startTimeUnixNano": str(_NS + number),
        "endTimeUnixNano": str(_NS + 2000000),
        "status": {"code": "STATUS_CODE_UNSET"},
    }
    if parent is not None:
        row["parentSpanId"] = f"{parent:016X}"
    return {**row, **overrides}


def batch(service: str, *spans: dict[str, Any]) -> dict[str, Any]:
    """同一个资源下的 Span 共享服务名称。"""
    service_attr = {"key": "service.name", "value": {"stringValue": service}}
    return {"resource": {"attributes": [service_attr]}, "scopeSpans": [{"spans": spans}]}


def test_unordered_tree_and_safe_attributes() -> None:
    """跨批次重建父子顺序，父节点耗时覆盖子节点，属性按白名单投影。"""
    root = span(10, traceId=_TRACE.upper(), endTimeUnixNano=str(_NS + 10 + 3000000))
    leaf = span(
        13,
        11,
        spanId="000000000000000D",
        parentSpanId=base64_id("000000000000000b"),
        kind="SPAN_KIND_CLIENT",
        name="read token=private-marker",
        status={"code": "STATUS_CODE_ERROR", "message": _URL},
        events=[{"name": _URL}],
        attributes=[
            {"key": "error.type", "value": {"stringValue": "timeout"}},
            {"key": "http.response.status_code", "value": {"intValue": "504"}},
            {"key": "server.address", "value": {"stringValue": "https://u:private-marker@host"}},
            {"key": "db.statement", "value": {"stringValue": _URL}},
            {"key": "exception.stacktrace", "value": {"stringValue": _URL}},
        ],
    )
    result = success(
        detail(_TRACE.upper()),
        {
            "batches": [
                batch("worker password=private-marker", leaf),
                batch("api", span(12, 10), span(11, 10), root),
            ]
        },
    )
    assert result["trace_id"] == _TRACE and result["found"] and not result["partial"]
    assert result["total_spans"] == 4 and not result["truncated"]
    rows = result["data"]
    assert [r["span_id"] for r in rows] == [f"{i:016x}" for i in (10, 11, 13, 12)]
    assert [r["depth"] for r in rows] == [0, 1, 2, 1]
    assert rows[0]["parent_span_id"] is None and rows[0]["duration_ms"] == 3
    assert rows[0]["service"] == "api" and rows[0]["kind"] == "SERVER"
    assert rows[2]["parent_span_id"] == rows[1]["span_id"]
    assert rows[2]["kind"] == "CLIENT" and rows[2]["status"] == "ERROR"
    assert rows[2]["start_time_ns"] == str(_NS + 13)
    assert rows[2]["service"].startswith("worker") and rows[2]["name"].startswith("read")
    attrs = rows[2]["attributes"]
    assert attrs["error.type"] == "timeout" and attrs["http.response.status_code"] == 504
    assert "db.statement" not in attrs and "exception.stacktrace" not in attrs


def test_missing_parent_and_multiple_roots() -> None:
    """保留断链节点的原父标识与子树，区分上游缺失和本地裁剪。"""
    group = batch("svc", span(4), span(3, 2), span(2, 999), span(1))
    result = success(detail(), {"batches": [group]})
    assert result["found"] and result["partial"] and not result["truncated"]
    assert result["count"] == result["total_spans"] == 4
    assert [s["depth"] for s in result["data"]] == [0, 0, 1, 0]
    assert result["data"][1]["parent_span_id"] == f"{999:016x}"


def test_equal_start_keeps_sibling_input_order() -> None:
    """同级节点起点相同，保留输入顺序，不能按 Span 标识强行排序。"""
    first = span(5, 1, startTimeUnixNano=str(_NS + 2))
    group = batch("api", first, span(2, 1), span(1))
    result = success(detail(), {"batches": [group]})
    assert [int(item["span_id"], 16) for item in result["data"]] == [1, 5, 2]


def test_retain_error_path_under_byte_limit() -> None:
    """大量较早的普通兄弟节点不能挤掉靠后的错误节点及其父路径。"""
    items = [span(1), *(span(i, 1, name="普通节点" * 20) for i in range(2, 150))]
    items.extend([span(150, 1), span(151, 150, status={"code": "STATUS_CODE_ERROR"})])
    result = success(detail(), {"batches": [batch("service", *items)]})
    assert result["truncated"] and not result["partial"]
    assert 3 <= result["count"] < result["total_spans"] == len(items)
    ids = [int(s["span_id"], 16) for s in result["data"]]
    assert ids[0] == 1 and ids[-2:] == [150, 151]
    assert result["data"][-1]["status"] == "ERROR"


def test_not_found_differs_from_error() -> None:
    """未找到调用链可能是尚未导出，不能解释为失败、截断或已获取的空树。"""
    reply = execute(detail(), httpx.Response(404, text=_URL))
    assert reply.status == "success" and isinstance(reply.result, dict)
    assert reply.result["found"] is False and reply.result["data"] == []
    assert reply.result["count"] == 0 and not reply.result["truncated"]


@pytest.mark.parametrize(
    "spans",
    [
        [span(1), span(1, spanId="0000000000000001")],
        [span(1), span(2, 3), span(3, 2)],
        [span(1, 1)],
        [span(1, traceId="a" * 32)],
        [span(1, spanId="not-base64!")],
        [span(1, spanId=None)],
        [span(1, name=["private-marker"])],
        [span(1, attributes=[{"key": "error.type", "value": "private-marker"}])],
        [span(1, parentSpanId="not-base64!")],
        [span(1, spanId="0" * 16)],
        [span(1, startTimeUnixNano=True)],
        [span(1, endTimeUnixNano=str(_NS - 1))],
    ],
)
def test_invalid_trace_is_not_partial_success(spans: list[dict[str, Any]]) -> None:
    """不能把环路、重复 ID、混入其他 Trace 或非法时间默默当成有效子树。"""
    reply = execute(detail(), httpx.Response(200, json={"batches": [batch("api", *spans)]}))
    assert reply.error_code == "execution_error" and reply.result is None


@pytest.mark.parametrize(
    ("call", "reply", "code"),
    [
        (search(), httpx.Response(400, text="parse error at line 1: " + _URL), "invalid_arguments"),
        (search(), httpx.Response(504, text=_URL), "tool_timeout"),
        (detail(), httpx.ReadTimeout(_URL), "tool_timeout"),
        (search(), httpx.ConnectError(_URL), "execution_error"),
        (detail(), httpx.Response(302, headers={"Location": _URL}), "execution_error"),
        (search(), httpx.Response(404, text=_URL), "execution_error"),
        (detail(), httpx.Response(500, text=_URL), "execution_error"),
        (detail(), httpx.Response(200, text=_URL), "execution_error"),
        (search(), httpx.Response(200, json={"traces": {}}), "execution_error"),
        (detail(), httpx.Response(200, json={"batches": {}}), "execution_error"),
        (detail(), httpx.Response(200, content=b" " * (1024**2) + b"{}"), "execution_error"),
    ],
)
def test_transport_and_api_errors(
    call: ToolCall, reply: httpx.Response | httpx.RequestError, code: str
) -> None:
    """区分 HTTP 错误、请求超时、非法响应和可修正的 TraceQL 语法错误。"""
    result = execute(call, reply)
    assert result.error_code == code and result.result is None


def test_tempo_search_omits_leading_zeroes_and_optional_fields() -> None:
    """实测搜索 ID 可能不到 32 位，匹配项可以只带状态而没有操作名。"""
    hit = summary(10)
    hit["traceID"] = _TRACE.lstrip("0")
    hit["rootTraceName"] = "SELECT payload FROM items WHERE id='private-marker'"
    hit["spanSet"] = hit["spanSets"][0]
    match = hit["spanSet"]["spans"][0]
    del match["name"]
    match["spanID"] = "A"
    match["attributes"].append({"key": "status", "value": {"stringValue": "error"}})
    (trace,) = success(search(), {"traces": [hit]})["data"]
    assert trace["trace_id"] == _TRACE
    (item,) = trace["matched_spans"]
    assert item["span_id"] == "0" * 15 + "a" and item["name"] is None
    assert item["attributes"] == {"status": "error"}
    assert success(detail(trace["trace_id"]), {"batches": [batch("api", span(10))]})["found"]


def test_direct_tools_and_fractional_second() -> None:
    """直接调用工具时验证时间按秒对齐，详情路径与父子标识保持规范。"""
    hit = summary(10)
    hit["spanSet"] = hit.pop("spanSets")[0]
    hit["traceID"] = base64_id(_TRACE)
    root = span(1, kind=2, status={"code": 1}, parentSpanId="")
    send = Mock(
        side_effect=[
            httpx.Response(200, json={"traces": [hit]}),
            httpx.Response(200, json={"batches": [batch("svc", root)]}),
        ]
    )
    with TempoClient(_URL, transport=httpx.MockTransport(send)) as client:
        result = SearchTraces(client).execute(
            {
                "query": _QUERY,
                "start": "2026-01-01T00:00:00.100Z",
                "end": "2026-01-01T00:00:00.900Z",
            }
        )
        assert isinstance(result, dict) and result["data"][0]["trace_id"] == _TRACE
        assert result["start"] == "2026-01-01T00:00:00Z"
        assert result["end"] == "2026-01-01T00:00:01Z"
        assert send.call_args.args[0].url.params["end"] == "1767225601"
        trace = GetTrace(client).execute({"trace_id": _TRACE.upper()})
        assert send.call_args.args[0].url.path.endswith("/api/traces/" + _TRACE)
        assert isinstance(trace, dict)
        assert trace["data"][0]["status"] == "OK" and trace["data"][0]["kind"] == "SERVER"
        with pytest.raises(ValueError):
            client.get_trace("../search", timeout_seconds=1)
        assert send.call_count == 2


def test_trace_id_normalized_before_repeat_detection() -> None:
    """相同 ID 的大小写不改变判重结果，空批次不同于 HTTP 404。"""
    state = ToolRunState()
    send = Mock(side_effect=lambda _: httpx.Response(200, json={"batches": []}))
    with TempoClient(_URL, transport=httpx.MockTransport(send)) as client:
        registry = ToolRegistry([GetTrace(client)])
        for _ in range(3):
            result = registry.execute(detail(), state=state).result
            assert isinstance(result, dict) and result["found"] and result["partial"]
            assert not result["truncated"] and result["count"] == 0
        assert registry.execute(detail(_TRACE.upper()), state=state).error_code == "duplicate_call"
        assert send.call_count == 3


def test_deep_trace_and_complete_parent_paths() -> None:
    """超过常见递归深度的调用链仍可解析，截断不制造新的断链。"""
    spans = [span(1)] + [span(i, i - 1) for i in range(2, 1201)]
    result = success(detail(), {"batches": [batch("svc", *reversed(spans))]})
    assert result["total_spans"] == 1200 and not result["partial"] and result["truncated"]
    assert 0 < result["count"] < 1200
    for depth, row in enumerate(result["data"]):
        assert row["depth"] == depth
        if depth:
            assert row["parent_span_id"] == result["data"][depth - 1]["span_id"]


@pytest.mark.parametrize(
    ("call", "response", "code"),
    [
        (
            search(),
            httpx.Response(400, text="invalid TraceQL query: private-marker"),
            "invalid_arguments",
        ),
        (
            search(),
            httpx.Response(503, text="context deadline exceeded: private-marker"),
            "tool_timeout",
        ),
        (search(), httpx.Response(200, json={"error": _URL, "traces": []}), "execution_error"),
        (search(), httpx.Response(200, json={"traces": [summary(0)]}), "execution_error"),
        (
            search(),
            httpx.Response(200, json={"traces": [summary(1) | {"durationMs": -1}]}),
            "execution_error",
        ),
        (detail(), httpx.Response(200, json={"batches": [None]}), "execution_error"),
        (detail(), httpx.Response(200, json={"batches": [{"resource": []}]}), "execution_error"),
        (detail(), httpx.Response(200, json={"batches": [{"scopeSpans": {}}]}), "execution_error"),
        (
            detail(),
            httpx.Response(200, json={"batches": [batch("svc", span(1, kind=999))]}),
            "execution_error",
        ),
    ],
)
def test_invalid_tempo_data(call: ToolCall, response: httpx.Response, code: str) -> None:
    """对损坏的协议字段和服务端错误采用统一的安全反馈。"""
    result = execute(call, response)
    assert result.error_code == code and result.result is None


@pytest.mark.parametrize(("end", "seconds"), [("00:00:01.900", 2), ("01:00:00.900", 3600)])
def test_absolute_window_alignment(end: str, seconds: int) -> None:
    """跨秒的短窗口覆盖末尾不足一秒的部分，满一小时不能额外增加一秒。"""
    send = Mock(return_value=httpx.Response(200, json={"traces": []}))
    with TempoClient(_URL, transport=httpx.MockTransport(send)) as client:
        result = ToolRegistry([SearchTraces(client)]).execute(
            search(start="2026-01-01T00:00:00.900Z", end=f"2026-01-01T{end}Z")
        )
    assert result.status == "success"
    params = send.call_args.args[0].url.params
    assert int(params["end"]) - int(params["start"]) == seconds


def test_operation_names_do_not_reveal_parameters() -> None:
    """操作名中意外出现的语句参数和完整请求地址不进入工具结果。"""
    group = batch(
        "api",
        span(1, name="DELETE /items/{id}"),
        span(2, 1, name="SELECT('private-marker')"),
        span(3, 1, name="EXEC procedure 'private-marker'"),
        span(4, 1, name="GET " + _URL),
    )
    rows = success(detail(), {"batches": [group]})["data"]
    assert rows[0]["name"] == "DELETE /items/{id}"
    assert [row["name"].split()[0] for row in rows[1:]] == ["SELECT", "EXEC", "GET"]
