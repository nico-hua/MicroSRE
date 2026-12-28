"""检查单条工具消息的压缩边界、分页安全、逐轮缓存与统计口径。"""

from threading import Barrier
from typing import Any

import pytest

from microsre.agent.loop import AgentLoop
from microsre.agent.messages import Message, ToolCall, ToolResult
from microsre.config import AgentConfig
from microsre.context.budget import ContextBudget
from microsre.context.compression import ToolResultCompressor
from microsre.context.manager import ContextManager
from microsre.context.stats import estimate_context, estimate_tool_tokens
from microsre.context.tokens import HeuristicTokenEstimator
from microsre.diagnosis.evidence import EvidenceStore
from microsre.tools.base import describe_tool
from microsre.tools.builtin.read_evidence import ReadEvidence
from microsre.tools.common.results import MAX_RESULT_BYTES, json_size
from microsre.tools.registry import ToolRegistry
from tests.fakes import FakeLLM, FakeTool


def _save(name: str, payload: dict[str, Any]) -> tuple[EvidenceStore, ToolResult]:
    """用同一份工具返回值构建独立快照和原始消息。"""
    store = EvidenceStore()
    eid = store.save(tool_name=name, tool_call_id="c", round_number=1, result=payload)
    return store, ToolResult(tool_call_id="c", status="success", evidence_id=eid, result=payload)


def _vector(service: str = "order") -> dict[str, Any]:
    """构造带零值的即时向量，所有标签和样本对都能按偏移复核。"""
    rows = [
        {"metric": {"service": service, "instance": str(i)}, "value": [100, str(i)]}
        for i in range(20)
    ]
    return {
        "source": "prometheus",
        "result_type": "vector",
        "time": "2026-01-01T00:00:00Z",
        "data": rows,
        "count": len(rows),
        "truncated": False,
    }


@pytest.mark.parametrize("source", ["prometheus", "loki"])
def test_matrix_preserves_series_extremes_and_non_finite_values(source: str) -> None:
    """首末点允许非有限值，极值必须有对应时间，空序列和无有限值时不虚构样本。"""
    values = [[i, str(i % 10)] for i in range(100)]
    values[0] = [0, "NaN"]
    values[41] = [41, "9.000000000000000001"]
    values[-1] = [99, "+Inf"]
    series = [
        {"metric": {"service": "gateway"}, "values": values},
        {"metric": {}, "values": []},
        {"metric": {"code": "other"}, "values": [[0, "-Inf"], [1, "NaN"]]},
    ]
    payload = {
        "source": source,
        "result_type": "matrix",
        "data": series,
        "count": 3,
        "truncated": True,
        "start": "2026-01-01T00:00:00Z",
        "end": "2026-01-01T00:10:00Z",
    }
    name = f"query_{source}"
    store, original = _save(name, payload)
    compressed, _ = ToolResultCompressor(1, store).compress(name, original)
    view = compressed.result
    assert view["compressed"] and view["truncated"]
    assert (view["shown_count"], view["omitted_count"]) == (3, 0)
    normal, empty, special = view["data"]
    assert normal == {
        "metric": series[0]["metric"],
        "offset": 0,
        "sample_count": 100,
        "omitted_samples": 96,
        "first": values[0],
        "last": values[-1],
        "min": [10, "0"],
        "max": values[41],
    }
    assert empty["sample_count"] == empty["omitted_samples"] == 0
    assert empty["first"] is empty["last"] is empty["min"] is empty["max"] is None
    assert special["min"] is special["max"] is None
    assert special["first"] == [0, "-Inf"] and special["last"] == [1, "NaN"]
    for i, item in enumerate(view["data"]):
        assert item["offset"] == i
        page = ReadEvidence(store).execute({"evidence_id": "E001", "offset": i, "limit": 1})
        assert page["data"] == [series[i]] and page["truncated"] and not page["page_truncated"]
    assert original.result == store.get("E001").result == payload


def test_rejects_series_that_only_fits_without_pagination_metadata() -> None:
    """非极值样本可大幅压缩，但整条序列带分页头无法回读时必须保留完整输入。"""
    points = [[0, "0"], [1, "0.1"], [2, "1"]]
    payload = _vector() | {
        "result_type": "matrix",
        "count": 1,
        "data": [{"metric": {}, "values": points}],
    }
    points[1][1] += "1" * (MAX_RESULT_BYTES - json_size(payload))
    assert json_size(payload) == MAX_RESULT_BYTES
    store, original = _save("query_prometheus", payload)
    page = ReadEvidence(store).execute({"evidence_id": "E001", "offset": 0, "limit": 1})
    assert page["page_truncated"] and page["count"] == 0
    result, _ = ToolResultCompressor(1, store).compress("query_prometheus", original)
    assert result is original


@pytest.mark.parametrize("invalid", [None, 0, -1, True, 2.5])
def test_invalid_threshold(invalid: Any) -> None:
    """直接注入的阈值也必须为正整数。"""
    with pytest.raises(ValueError, match="tool_result_compression_threshold_tokens"):
        AgentConfig(tool_result_compression_threshold_tokens=invalid)
    with pytest.raises(ValueError, match="正整数"):
        ToolResultCompressor(invalid, EvidenceStore())


def test_threshold_uses_complete_message_and_requires_savings() -> None:
    """只有严格超出单条协议消息阈值且候选更短时才替换整条向量。"""
    name = "query_prometheus"
    store, original = _save(name, _vector())
    estimator = HeuristicTokenEstimator()
    tokens = estimate_tool_tokens(original, estimator)
    assert ToolResultCompressor(tokens, store).compress(name, original) == (original, tokens)
    compressed, after = ToolResultCompressor(tokens - 1, store).compress(name, original)
    assert after == estimate_tool_tokens(compressed, estimator) < tokens
    view = compressed.result
    assert view["time"] == original.result["time"]
    assert view["shown_count"] + view["omitted_count"] == view["count"] == 20
    assert view["data"][0]["value"] == [100, "0"]
    for row in view["data"]:
        assert row == original.result["data"][row["offset"]] | {"offset": row["offset"]}

    class Constant:
        """模拟压缩前后估算相等的情况。"""

        def estimate(self, text: str) -> int:
            """每个片段都计为 100 Token。"""
            return 100

    assert ToolResultCompressor(1, store, Constant()).compress(name, original) == (original, 100)


@pytest.mark.parametrize(
    ("name", "changes"),
    [
        ("query_prometheus", {"data": [], "count": 0}),
        ("query_prometheus", {"result_type": "scalar", "data": [100, "0"], "count": 1}),
        ("query_prometheus", {"result_type": "string", "data": [100, "text"], "count": 1}),
        ("query_prometheus", {"data": [{"metric": {}}], "count": 1}),
        ("query_prometheus", {"source": "mcp"}),
        ("get_current_time", {}),
        ("read_evidence", {}),
        ("remote__query_prometheus", {}),
        (
            "get_trace",
            {
                "source": "tempo",
                "result_type": "trace",
                "count": 1,
                "data": [{"span_id": "1", "parent_span_id": None, "attributes": None}],
            },
        ),
    ],
)
def test_no_summary_for_unsupported_results(name: str, changes: dict[str, Any]) -> None:
    """即使错误地分配了证据编号，未支持的来源和结构仍然原样发送。"""
    store, original = _save(name, _vector() | changes)
    assert ToolResultCompressor(1, store).compress(name, original)[0] is original


def test_failed_and_unverified_results_are_unchanged() -> None:
    """成功状态、证据编号、工具名、调用标识与快照必须全部匹配。"""
    name = "query_prometheus"
    store, original = _save(name, _vector())
    compressor = ToolResultCompressor(1, store)
    failed = ToolResult(tool_call_id="c", status="error", error_code="tool_timeout", error="超时")
    for result in (
        failed,
        original.model_copy(update={"evidence_id": None}),
        original.model_copy(update={"evidence_id": "E002"}),
        original.model_copy(update={"tool_call_id": "other"}),
        original.model_copy(update={"result": _vector("payment")}),
    ):
        assert compressor.compress(name, result)[0] is result
    assert compressor.compress("query_loki", original)[0] is original


def test_incremental_cache_and_budget_follow_sent_messages(monkeypatch: pytest.MonkeyPatch) -> None:
    """回填时只压缩一次，重建缓存或工具定义变化时保留历史里的精简结果。"""
    name = "query_prometheus"
    store, original = _save(name, _vector())
    definitions = [describe_tool(FakeTool({}, name)), describe_tool(ReadEvidence(store))]
    call = ToolCall(tool_call_id="c", name=name)
    history = [
        Message(role="assistant", tool_calls=[call]),
        Message(role="tool", tool_result=original),
    ]

    class Counter:
        """用文本长度估算并记录实际估算次数。"""

        calls = 0

        def estimate(self, text: str) -> int:
            """每次接收一个序列化片段。"""
            self.calls += 1
            return len(text)

    estimator = Counter()
    before = estimate_context(history, definitions, Counter(), None).estimated_input_tokens
    manager = ContextManager(
        estimator,
        config=AgentConfig(
            context_budget=ContextBudget(context_window=before - 1),
            tool_result_compression_threshold_tokens=1,
        ),
        evidence_store=store,
    )
    history[1:] = manager.build_tool_messages([call], [original])
    assert history[1].tool_result.result["compressed"] is True
    assert original.result == store.get("E001").result == _vector()
    monkeypatch.setattr(ToolResultCompressor, "compress", lambda *a, **kw: pytest.fail("重复压缩"))
    first = manager.build(history, definitions)
    sent = first.messages
    after = estimate_context(sent, definitions, Counter(), None).estimated_input_tokens
    assert first.stats.estimated_input_tokens_before_compression == before
    assert first.stats.budget.estimated_input_tokens == after < before
    assert first.stats.budget.status != "exceeded"
    assert first.stats.saved_tokens == before - after
    sent[-1].tool_result.result["data"].clear()
    assert first.messages[-1].tool_result.result["data"]
    calls = estimator.calls
    history.append(Message(role="assistant", content="继续"))
    second = manager.build(history, definitions)
    assert second.messages[:-1] == first.messages and estimator.calls == calls + 1
    assert second.stats.saved_tokens == first.stats.saved_tokens
    assert second.stats.compressed_result_count == 1
    manager.invalidate_cache()
    assert manager.build(history, definitions).messages == second.messages
    assert estimator.calls > calls + 1
    assert manager.build(history, definitions[:1]).messages == history
    assert manager.build(history, definitions).messages == second.messages
    original.result["data"][0]["value"][1] = "99"
    assert history[1].tool_result.result["data"][0]["value"][1] == "0"
    history[1].tool_result.result["data"][0]["metric"]["service"] = "a" * 12000
    replaced = manager.build(history, definitions)
    assert replaced.stats.saved_tokens == replaced.stats.compressed_result_count == 0
    assert replaced.stats.budget.status == "exceeded"
    history[1] = Message(role="tool", tool_result=original)
    rebuilt = manager.build(history, definitions)
    assert rebuilt.messages == history and rebuilt.stats.round_number == 7
    assert rebuilt.stats.compressed_result_count == rebuilt.stats.saved_tokens == 0


def test_parallel_results_and_repeated_call_ids_are_isolated_by_round() -> None:
    """同批并发按请求顺序编号，跨轮同名 ID 和最后一批未发送结果不干扰统计。"""
    barrier = Barrier(2, timeout=5)

    class ParallelQuery(FakeTool):
        """两次查询都进入工具实现后才允许返回。"""

        provides_evidence = True
        supports_concurrency = True

        def execute(self, arguments: dict[str, Any]) -> dict[str, Any]:
            """模拟两项独立查询。"""
            barrier.wait()
            return _vector(arguments["service"])

    tool = ParallelQuery({}, "query_prometheus")
    registry = ToolRegistry([tool, ReadEvidence()])
    batch = Message(
        role="assistant",
        tool_calls=[
            ToolCall(tool_call_id=service, name=tool.name, arguments={"service": service})
            for service in ("order", "payment")
        ],
    )
    model = FakeLLM(batch, batch, batch)
    result = AgentLoop(
        model,
        registry=registry,
        config=AgentConfig(max_steps=3, tool_result_compression_threshold_tokens=1),
        context_manager=ContextManager(),
    ).run("检查服务")
    assert result.stop_reason == "max_steps" and len(result.evidence_index) == 6
    assert result.stats.tool_execution_count == result.stats.tool_call_count == 6
    assert [r.compressed_result_count for r in result.stats.context_rounds] == [0, 2, 4]
    assert result.stats.compressed_result_count == 6
    written = [m.tool_result for m in result.messages if m.tool_result]
    assert [r.evidence_id for r in written] == [f"E{i:03}" for i in range(1, 7)]
    assert all(r.result["compressed"] for r in written)
    before = result.stats.cumulative_estimated_input_tokens_before_compression
    assert result.stats.saved_tokens == before - result.stats.cumulative_estimated_input_tokens > 0
    assert result.stats.savings_ratio == pytest.approx(result.stats.saved_tokens / before)
    sent = [m.tool_result for m in model.histories[-1] if m.role == "tool"]
    assert [r.evidence_id for r in sent] == ["E001", "E002", "E003", "E004"]
    for message in sent:
        assert message.result["compressed"]
        assert message.result["data"][0]["metric"]["service"] == message.tool_call_id
    for entry in result.evidence_index:
        assert "compressed" not in result.get_evidence(entry["evidence_id"]).result
