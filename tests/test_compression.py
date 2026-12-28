"""检查单条工具消息的压缩边界、分页安全、缓存失效与证据保留。"""

from threading import Barrier
from typing import Any

import pytest

from microsre.agent.messages import Message, ToolCall, ToolResult
from microsre.config import AgentConfig
from microsre.context.tokens import HeuristicTokenEstimator, estimate_tool_tokens
from microsre.diagnosis.evidence import EvidenceStore
from microsre.tools.builtin.read_evidence import ReadEvidence
from microsre.tools.common.results import MAX_RESULT_BYTES, json_size
from microsre.tools.compression import ToolResultCompressor
from microsre.tools.registry import ToolRegistry
from tests.fakes import FakeLLM, FakeTool, make_agent, saved_evidence, saved_messages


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
    compressed = ToolResultCompressor(1).compress(name, original, store)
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
        page = ReadEvidence().execute(
            {"evidence_id": "E001", "offset": i, "limit": 1}, evidence_store=store
        )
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
    page = ReadEvidence().execute(
        {"evidence_id": "E001", "offset": 0, "limit": 1}, evidence_store=store
    )
    assert page["page_truncated"] and page["count"] == 0
    result = ToolResultCompressor(1).compress("query_prometheus", original, store)
    assert result is original


@pytest.mark.parametrize("invalid", [None, 0, -1, True, 2.5])
def test_invalid_threshold(invalid: Any) -> None:
    """直接注入的阈值也必须为正整数。"""
    with pytest.raises(ValueError, match="tool_result_compression_threshold_tokens"):
        AgentConfig(tool_result_compression_threshold_tokens=invalid)
    with pytest.raises(ValueError, match="正整数"):
        ToolResultCompressor(invalid)


def test_threshold_uses_complete_message_and_requires_savings() -> None:
    """只有严格超出单条协议消息阈值且候选更短时才替换整条向量。"""
    name = "query_prometheus"
    store, original = _save(name, _vector())
    estimator = HeuristicTokenEstimator()
    tokens = estimate_tool_tokens(original, estimator)
    assert ToolResultCompressor(tokens).compress(name, original, store) is original
    compressed = ToolResultCompressor(tokens - 1).compress(name, original, store)
    assert estimate_tool_tokens(compressed, estimator) < tokens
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

    assert ToolResultCompressor(1, Constant()).compress(name, original, store) is original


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
    assert ToolResultCompressor(1).compress(name, original, store) is original


def test_failed_and_unverified_results_are_unchanged() -> None:
    """成功状态、证据编号、工具名、调用标识与快照必须全部匹配。"""
    name = "query_prometheus"
    store, original = _save(name, _vector())
    compressor = ToolResultCompressor(1)
    failed = ToolResult(tool_call_id="c", status="error", error_code="tool_timeout", error="超时")
    for result in (
        failed,
        original.model_copy(update={"evidence_id": None}),
        original.model_copy(update={"evidence_id": "E002"}),
        original.model_copy(update={"tool_call_id": "other"}),
        original.model_copy(update={"result": _vector("payment")}),
    ):
        assert compressor.compress(name, result, store) is result
    assert compressor.compress("query_loki", original, store) is original


def test_parallel_results_and_repeated_call_ids_are_isolated_by_round() -> None:
    """同批并发按请求顺序编号，跨轮同名 ID 和末轮回填不影响证据关联。"""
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
    registry = ToolRegistry([tool, ReadEvidence()], compressor=ToolResultCompressor(1))
    batch = Message(
        role="assistant",
        tool_calls=[
            ToolCall(tool_call_id=service, name=tool.name, arguments={"service": service})
            for service in ("order", "payment")
        ],
    )
    model = FakeLLM(batch, batch, batch)
    result = make_agent(
        model,
        registry=registry,
        config=AgentConfig(max_steps=3, tool_result_compression_threshold_tokens=1),
    ).run("检查服务")
    assert result.stop_reason == "max_steps" and len(saved_evidence().index()) == 6
    written = [m.tool_result for m in saved_messages() if m.tool_result]
    assert [r.evidence_id for r in written] == [f"E{i:03}" for i in range(1, 7)]
    assert all(r.result["compressed"] for r in written)
    sent = [m.tool_result for m in model.histories[-1] if m.role == "tool"]
    assert [r.evidence_id for r in sent] == ["E001", "E002", "E003", "E004"]
    for message in sent:
        assert message.result["compressed"]
        assert message.result["data"][0]["metric"]["service"] == message.tool_call_id
    for entry in saved_evidence().index():
        assert "compressed" not in saved_evidence().get(entry["evidence_id"]).result
