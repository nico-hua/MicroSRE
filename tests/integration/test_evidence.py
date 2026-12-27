"""用真实工具和离线传输验证本次调查内的证据复核与跨源关联。"""

import json
from collections.abc import Sequence
from typing import Any

import httpx
import pytest

from microsre.agent.loop import AgentLoop
from microsre.agent.messages import Message, ToolCall
from microsre.tools.loki.client import LokiClient
from microsre.tools.loki.tools import QueryLoki
from microsre.tools.registry import ToolRegistry
from microsre.tools.tempo.client import TempoClient
from microsre.tools.tempo.tools import GetTrace
from tests.fakes import FakeLLM


def _request(call_id: str, name: str, **args: Any) -> Message:
    """让每轮模型只请求一项工具，下一轮从真实回填中选择参数。"""
    call = ToolCall(tool_call_id=call_id, name=name, arguments=args)
    return Message(role="assistant", tool_calls=[call])


@pytest.mark.parametrize("threshold", [None, 512])
def test_agent_reads_loki_evidence_before_fetching_trace(threshold: int | None) -> None:
    """从快照第二条日志取 Trace ID，复用循环时不得读到上次调查的证据。"""
    trace_id = "0123456789abcdef" * 2
    span_id = "0123456789abcdef"
    requests: list[tuple[str, str]] = []

    def respond(request: httpx.Request) -> httpx.Response:
        """只有第二条普通日志含目标标识，另外几条明确的错误日志会优先展示。"""
        requests.append((request.url.host, request.url.path))
        if request.url.host == "loki.invalid":
            values = []
            for i in range(12):
                line = {
                    "level": "error" if 2 <= i <= 5 else "info",
                    "message": f"请求 {i} " + "完成处理" * 40,
                }
                if i == 1:
                    line.update(trace_id=trace_id, span_id=span_id, password="private-marker")
                values.append([str(1767225615000000001 - i), json.dumps(line)])
            stream = {"stream": {"service_name": "payment"}, "values": values}
            data = {"resultType": "streams", "result": [stream]}
            return httpx.Response(200, json={"status": "success", "data": data})
        span = {
            "traceId": trace_id,
            "spanId": span_id,
            "name": "POST /payments",
            "kind": "SPAN_KIND_SERVER",
            "startTimeUnixNano": "1767225614900000000",
            "endTimeUnixNano": "1767225615000000000",
            "status": {"code": "STATUS_CODE_ERROR", "message": "private-marker"},
        }
        batch = {"scopeSpans": [{"spans": [span]}]}
        return httpx.Response(200, json={"batches": [batch]})

    def read_log(history: Sequence[Message]) -> Message:
        """从实际工具响应取得本次调查分配的证据编号。"""
        logs = history[-1].tool_result
        assert logs and logs.tool_call_id == "logs" and logs.evidence_id == "E001"
        assert isinstance(logs.result, dict) and logs.result["count"] == 12
        assert not logs.result["truncated"]
        if threshold is not None:
            assert logs.result["compressed"] and logs.result["omitted_count"] > 0
            assert 1 not in {item["offset"] for item in logs.result["data"]}
            assert trace_id not in logs.model_dump_json()
        return _request("page", "read_evidence", evidence_id=logs.evidence_id, offset=1, limit=1)

    def fetch_trace(history: Sequence[Message]) -> Message:
        """只从读取页提取标识，证据读取本身不生成新证据。"""
        page = history[-1].tool_result
        assert page and page.tool_call_id == "page" and page.evidence_id is None
        assert isinstance(page.result, dict) and page.result["evidence_id"] == "E001"
        assert page.result["offset"] == 1 and not page.result["page_truncated"]
        (entry,) = page.result["data"]
        assert entry["line"]["password"] == "[已隐藏]"
        return _request("trace", "get_trace", trace_id=entry["line"]["trace_id"])

    def answer(history: Sequence[Message]) -> Message:
        """对照已读日志和实际返回的 Span，再生成回答。"""
        detail = history[-1].tool_result
        page = history[-3].tool_result
        assert detail and detail.tool_call_id == "trace" and detail.evidence_id == "E002"
        assert isinstance(detail.result, dict) and page and isinstance(page.result, dict)
        (span,) = detail.result["data"]
        assert span["span_id"] == page.result["data"][0]["line"]["span_id"]
        return Message(role="assistant", content=f"{span['name']} 的状态为 {span['status']}")

    logs = _request(
        "logs",
        "query_loki",
        query='{service_name="payment"}',
        start="2026-01-01T00:00:00Z",
        end="2026-01-01T00:01:00Z",
    )
    model = FakeLLM(
        logs,
        read_log,
        fetch_trace,
        answer,
        _request("page", "read_evidence", evidence_id="E001"),
        Message(role="assistant", content="本次调查尚无对应证据。"),
    )
    with (
        LokiClient("https://loki.invalid", transport=httpx.MockTransport(respond)) as loki,
        TempoClient("https://tempo.invalid", transport=httpx.MockTransport(respond)) as tempo,
    ):
        registry = ToolRegistry([QueryLoki(loki), GetTrace(tempo)], evidence_enabled=True)
        agent = AgentLoop(
            model, registry=registry, tool_result_compression_threshold_tokens=threshold
        )
        result = agent.run("核对支付请求的第二条日志和对应调用链。")
        following = agent.run("查看 E001。")

    assert registry.list_names() == ["query_loki", "get_trace"]
    assert [tool["name"] for tool in model.tools[0]] == [*registry.list_names(), "read_evidence"]
    assert model.tools == [model.tools[0]] * 6
    assert requests == [
        ("loki.invalid", "/loki/api/v1/query_range"),
        ("tempo.invalid", f"/api/traces/{trace_id}"),
    ]
    assert result.final_answer == "POST /payments 的状态为 ERROR"
    assert result.model_call_count == result.stats.model_request_count == 4
    assert result.tool_call_count == result.stats.tool_execution_count == 3
    original = result.messages[2].tool_result
    page = model.histories[2][-1].tool_result
    assert original and page and "compressed" not in original.result
    assert len(original.result["data"]) == 12
    assert page.result["data"] == [original.result["data"][1]]
    if threshold is None:
        assert model.histories[3] == result.messages[:-1]
    else:
        assert model.histories[3][2] == model.histories[1][2] != result.messages[2]
        assert model.histories[3][3:] == result.messages[3:-1]
        assert [row.compressed_result_count for row in result.stats.context_rounds] == [0, 1, 1, 1]
    assert following.stats.compressed_result_count == 0
    assert set(result.stats.context_rounds[-1].tool_result_tokens_by_name) == {
        "query_loki",
        "read_evidence",
        "get_trace",
    }
    for number, message in [("E001", result.messages[2]), ("E002", result.messages[6])]:
        evidence = result.get_evidence(number)
        assert evidence and message.tool_result and evidence.result == message.tool_result.result
        assert "private-marker" not in str(evidence.result)
    assert result.get_evidence("E003") is None
    assert following.get_evidence("E001") is None
    missing = model.histories[-1][-1].tool_result
    assert missing and missing.error_code == "invalid_arguments" and missing.evidence_id is None
