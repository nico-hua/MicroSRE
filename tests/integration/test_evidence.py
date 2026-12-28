"""用真实工具和离线传输验证本次调查内的证据复核与跨源关联。"""

import json
from collections.abc import Iterator, Sequence
from typing import Any

import httpx
import pytest

from microsre.agent.loop import AgentLoop
from microsre.agent.messages import Message, ToolCall
from microsre.agent.prompts import build_system_prompt
from microsre.config import AgentConfig
from microsre.context.budget import ContextBudget
from microsre.context.manager import ContextManager
from microsre.context.stats import estimate_message_tokens
from microsre.context.tokens import HeuristicTokenEstimator
from microsre.tools.builtin.read_evidence import ReadEvidence
from microsre.tools.loki.client import LokiClient
from microsre.tools.loki.tools import QueryLoki
from microsre.tools.registry import ToolRegistry
from microsre.tools.tempo.client import TempoClient
from microsre.tools.tempo.tools import GetTrace
from tests.fakes import FakeLLM

TRACE_ID = "0123456789abcdef" * 2


def _request(call_id: str, name: str, **args: Any) -> Message:
    """让每轮模型只请求一项工具，下一轮从真实回填中选择参数。"""
    call = ToolCall(tool_call_id=call_id, name=name, arguments=args)
    return Message(role="assistant", tool_calls=[call])


@pytest.fixture
def evidence_registry() -> Iterator[ToolRegistry]:
    """复用真实工具，只允许调查各访问一次 Loki 和 Tempo。"""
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
                    line.update(trace_id=TRACE_ID, span_id=span_id, password="private-marker")
                values.append([str(1767225615000000001 - i), json.dumps(line)])
            stream = {"stream": {"service_name": "payment"}, "values": values}
            data = {"resultType": "streams", "result": [stream]}
            return httpx.Response(200, json={"status": "success", "data": data})
        span = {
            "traceId": TRACE_ID,
            "spanId": span_id,
            "name": "POST /payments",
            "kind": "SPAN_KIND_SERVER",
            "startTimeUnixNano": "1767225614900000000",
            "endTimeUnixNano": "1767225615000000000",
            "status": {"code": "STATUS_CODE_ERROR", "message": "private-marker"},
        }
        batch = {"scopeSpans": [{"spans": [span]}]}
        return httpx.Response(200, json={"batches": [batch]})

    with (
        LokiClient("https://loki.invalid", transport=httpx.MockTransport(respond)) as loki,
        TempoClient("https://tempo.invalid", transport=httpx.MockTransport(respond)) as tempo,
    ):
        yield ToolRegistry([QueryLoki(loki), GetTrace(tempo), ReadEvidence()])
    assert requests == [
        ("loki.invalid", "/loki/api/v1/query_range"),
        ("tempo.invalid", f"/api/traces/{TRACE_ID}"),
    ]


def _query_logs() -> Message:
    """查询固定窗口，避免测试依赖当前系统时间。"""
    return _request(
        "logs",
        "query_loki",
        query='{service_name="payment"}',
        start="2026-01-01T00:00:00Z",
        end="2026-01-01T00:01:00Z",
    )


def _fetch_trace(history: Sequence[Message]) -> Message:
    """只从读取页提取标识，证据读取本身不生成新证据。"""
    page = history[-1].tool_result
    assert page and page.tool_call_id == "page" and page.evidence_id is None
    assert isinstance(page.result, dict) and page.result["evidence_id"] == "E001"
    assert page.result["offset"] == 1 and not page.result["page_truncated"]
    (entry,) = page.result["data"]
    assert entry["line"]["password"] == "[已隐藏]"
    return _request("trace", "get_trace", trace_id=entry["line"]["trace_id"])


def _answer(history: Sequence[Message]) -> Message:
    """对照已读日志和实际返回的 Span，再生成回答。"""
    detail = history[-1].tool_result
    page = history[-3].tool_result
    assert detail and detail.tool_call_id == "trace" and detail.evidence_id == "E002"
    assert isinstance(detail.result, dict) and page and isinstance(page.result, dict)
    (span,) = detail.result["data"]
    assert span["span_id"] == page.result["data"][0]["line"]["span_id"]
    return Message(role="assistant", content=f"{span['name']} 的状态为 {span['status']}")


@pytest.mark.parametrize(("threshold", "compressed"), [(16_384, False), (512, True)])
def test_agent_reads_loki_evidence_before_fetching_trace(
    threshold: int, compressed: bool, evidence_registry: ToolRegistry
) -> None:
    """从快照第二条日志取 Trace ID，复用循环时不得读到上次调查的证据。"""

    def read_log(history: Sequence[Message]) -> Message:
        """从实际工具响应取得本次调查分配的证据编号。"""
        logs = history[-1].tool_result
        assert logs and logs.tool_call_id == "logs" and logs.evidence_id == "E001"
        assert isinstance(logs.result, dict) and logs.result["count"] == 12
        assert not logs.result["truncated"]
        if compressed:
            assert logs.result["compressed"] and logs.result["omitted_count"] > 0
            assert 1 not in {item["offset"] for item in logs.result["data"]}
            assert TRACE_ID not in logs.model_dump_json()
        return _request("page", "read_evidence", evidence_id=logs.evidence_id, offset=1, limit=1)

    model = FakeLLM(
        _query_logs(),
        read_log,
        _fetch_trace,
        _answer,
        _request("page", "read_evidence", evidence_id="E001"),
        Message(role="assistant", content="本次调查尚无对应证据。"),
    )
    registry = evidence_registry
    agent = AgentLoop(
        model,
        registry=registry,
        config=AgentConfig(tool_result_compression_threshold_tokens=threshold),
        context_manager=ContextManager(),
    )
    result = agent.run("核对支付请求的第二条日志和对应调用链。")
    agent.clear_session()
    following = agent.run("查看 E001。")

    assert registry.list_names() == ["query_loki", "get_trace", "read_evidence"]
    assert [tool["name"] for tool in model.tools[0]] == registry.list_names()
    assert model.tools == [model.tools[0]] * 6
    assert result.final_answer == "POST /payments 的状态为 ERROR"
    assert result.model_call_count == result.stats.model_request_count == 4
    assert result.tool_call_count == result.stats.tool_execution_count == 3
    original = result.get_evidence("E001")
    page = model.histories[2][-1].tool_result
    assert original and page and "compressed" not in original.result
    assert len(original.result["data"]) == 12
    assert page.result["data"] == [original.result["data"][1]]
    assert model.histories[3] == result.messages[:-1]
    assert model.histories[1][-1] == result.messages[3]
    if compressed:
        assert result.messages[3].tool_result.result["compressed"]
        assert [row.compressed_result_count for row in result.stats.context_rounds] == [0, 1, 1, 1]
    assert following.stats.compressed_result_count == 0
    assert set(result.stats.context_rounds[-1].tool_result_tokens_by_name) == {
        "query_loki",
        "read_evidence",
        "get_trace",
    }
    for number, message in [("E001", result.messages[3]), ("E002", result.messages[7])]:
        evidence = result.get_evidence(number)
        assert evidence and message.tool_result and number == message.tool_result.evidence_id
        if number == "E002" or not compressed:
            assert evidence.result == message.tool_result.result
        assert "private-marker" not in str(evidence.result)
    assert result.get_evidence("E003") is None
    assert following.get_evidence("E001") is None
    missing = model.histories[-1][-1].tool_result
    assert missing and missing.error_code == "invalid_arguments" and missing.evidence_id is None


def test_compacted_loki_history_guides_evidence_read_and_tempo(
    evidence_registry: ToolRegistry,
) -> None:
    """前几页日志触发历史裁剪，模型再从摘要定位证据并核对被省略的调用链。"""
    question = "核对支付日志中的错误，再检查第二条日志的调用链。"

    system = Message(role="system", content=build_system_prompt(6))
    (system_tokens,) = estimate_message_tokens([system], HeuristicTokenEstimator())

    def inspect_errors(history: Sequence[Message]) -> Message:
        """首轮压缩已省略目标记录，先读取错误日志所在页。"""
        logs = history[-1].tool_result
        assert logs and logs.result["compressed"] and TRACE_ID not in logs.model_dump_json()
        assert 1 not in {item["offset"] for item in logs.result["data"]}
        return _request("errors", "read_evidence", evidence_id=logs.evidence_id, offset=3, limit=3)

    def next_page(history: Sequence[Message]) -> Message:
        """读取相邻两条日志，加入这批结果后才超过输入预算。"""
        page = history[-1].tool_result.result
        assert page["has_more"] and all(row["line"]["level"] == "error" for row in page["data"])
        return _request(
            "after",
            "read_evidence",
            evidence_id=page["evidence_id"],
            offset=page["offset"] + page["count"],
            limit=2,
        )

    def summarize(messages: Sequence[Message]) -> Message:
        """只根据压缩后的历史生成摘要，不得重新加载完整日志。"""
        system, user = messages
        assert system.role == "system" and user.role == "user"
        payload = json.loads(user.content)
        assert payload["question"] == question and not payload["previous_summary"]
        assert TRACE_ID not in user.content and "private-marker" not in user.content
        logs = payload["history"][1]
        assert logs["role"] == "tool" and logs["result"]["compressed"]
        assert logs["result"] == model.histories[1][-1].tool_result.result
        summary = {
            "findings": [{"text": "支付日志含错误。", "evidence_ids": [logs["evidence_id"]]}],
            "hypotheses": [],
            "counter_evidence": [],
            "pending_checks": ["核对第二条日志的调用链。"],
        }
        return Message(role="assistant", content=json.dumps(summary, ensure_ascii=False))

    def read_from_summary(history: Sequence[Message]) -> Message:
        """主模型已看不到原日志调用，使用摘要中的编号定位遗漏的记录。"""
        current_system, summary, user, recent, page = history
        assert current_system == system
        assert user.content == question and summary.role == "assistant"
        assert recent.tool_calls[0].tool_call_id == page.tool_result.tool_call_id == "after"
        assert TRACE_ID not in str(history)
        data = json.loads(summary.content.split("\n", 1)[1])
        (evidence_id,) = data["findings"][0]["evidence_ids"]
        return _request("page", "read_evidence", evidence_id=evidence_id, offset=1, limit=1)

    model = FakeLLM(
        _query_logs(),
        inspect_errors,
        next_page,
        summarize,
        read_from_summary,
        _fetch_trace,
        _answer,
    )
    result = AgentLoop(
        model,
        registry=evidence_registry,
        config=AgentConfig(
            context_budget=ContextBudget(context_window=system_tokens + 5000),
            tool_result_compression_threshold_tokens=512,
            summary_max_tokens=512,
            max_steps=6,
        ),
        context_manager=ContextManager(),
    ).run(question)

    stats = result.stats
    assert (
        result.stop_reason == "final_answer"
        and result.final_answer == "POST /payments 的状态为 ERROR"
    )
    assert result.model_call_count == stats.model_request_count == len(stats.context_rounds) == 6
    assert result.tool_call_count == stats.tool_execution_count == 5
    assert stats.history_compaction_count == stats.summary_request_count == 1
    assert model.tools == [model.tools[0]] * 3 + [[]] + [model.tools[0]] * 3
    assert model.histories[4][:2] == model.histories[5][:2] == model.histories[6][:2]
    assert [row.summary_tokens > 0 for row in stats.context_rounds] == [False] * 3 + [True] * 3
    assert [row.compressed_result_count for row in stats.context_rounds] == [0, 1, 1, 0, 0, 0]
    assert all(row.budget.exceeded_tokens == 0 for row in stats.context_rounds)
    assert len(result.messages) == 13 and result.messages[3] == model.histories[1][-1]
    evidence = result.get_evidence("E001")
    assert evidence and len(evidence.result["data"]) == 12 and "compressed" not in evidence.result
    assert result.messages[9].tool_result.result["data"] == [evidence.result["data"][1]]
    assert [entry["round_number"] for entry in result.evidence_index] == [1, 5]
