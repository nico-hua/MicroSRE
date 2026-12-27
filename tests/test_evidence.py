"""验证调查证据的快照边界、按记录读取和调用生命周期。"""

from datetime import UTC, datetime
from typing import Any

import pytest
from pydantic import JsonValue, ValidationError

from microsre.agent.loop import AgentLoop
from microsre.agent.messages import Message, ToolCall, ToolResult
from microsre.agent.stats import ExecutionStats
from microsre.diagnosis.evidence import EvidenceStore
from microsre.tools.builtin.current_time import GetCurrentTime
from microsre.tools.common.results import MAX_RESULT_BYTES, json_size
from microsre.tools.evidence import ReadEvidence
from microsre.tools.registry import ToolRegistry
from tests.fakes import FakeLLM, FakeTool


def save(store: EvidenceStore, value: JsonValue) -> str:
    """保存不含调用参数的模拟查询结果。"""
    return store.save(tool_name="lookup", tool_call_id="lookup-1", round_number=2, result=value)


def read(value: JsonValue, **arguments: Any) -> dict[str, Any]:
    """通过统一注册器读取单条证据，包含严格校验与默认参数。"""
    store = EvidenceStore()
    arguments["evidence_id"] = save(store, value)
    call = ToolCall(name="read_evidence", tool_call_id="read", arguments=arguments)
    result = ToolRegistry([ReadEvidence(store)]).execute(call)
    assert result.status == "success" and result.evidence_id is None
    assert isinstance(result.result, dict) and json_size(result.result) <= MAX_RESULT_BYTES
    return result.result


def test_evidence_and_index_are_isolated_from_mutation() -> None:
    """保存时和返回时均隔离嵌套结果，索引只含来源信息。"""
    store = EvidenceStore()
    original = {"data": [{"line": "first", "password": "private-marker"}]}
    before = datetime.now(UTC)
    assert save(store, original) == "E001"
    assert original["data"][0]["password"] == "private-marker"
    original["data"].clear()
    first = store.get("E001")
    assert first and first.result == {"data": [{"line": "first", "password": "[已隐藏]"}]}
    assert before <= first.collected_at <= datetime.now(UTC)
    first.result["data"][0]["line"] = "edited"
    again = store.get("E001")
    assert again and again.result["data"][0]["line"] == "first"
    index = store.index()
    assert index == [first.model_dump(mode="json", exclude={"result"})]
    index[0]["tool_name"] = "changed"
    assert store.index()[0]["tool_name"] == "lookup"
    assert store.get("E002") is None


def test_metrics_and_trace_pages_preserve_original_scope() -> None:
    """翻页只改变本页数量，快照已有的截断和断链标志始终保留。"""
    metrics = [f"metric_{i}" for i in range(11)]
    result = {"source": "prometheus", "metrics": metrics, "truncated": False}
    page = read(result)
    assert page["data"] == metrics[:10] and page["source"] == "prometheus"
    assert page["offset"] == 0 and page["limit"] == page["count"] == 10
    assert page["total"] == 11 and page["has_more"]
    assert not page["truncated"] and not page["page_truncated"]
    assert read(result, offset=10, limit=50)["data"] == metrics[10:]
    assert read(result, offset=11)["data"] == []

    trace = {
        "source": "tempo",
        "result_type": "trace",
        "trace_id": "a" * 32,
        "total_spans": 25,
        "partial": True,
        "truncated": True,
        "data": [{"depth": 0}, {"depth": 1}],
    }
    last = read(trace, offset=1, limit=1)
    assert last["data"] == [{"depth": 1}] and not last["has_more"]
    assert last["total"] == 2 and last["count"] == 1
    for name in ("partial", "truncated", "total_spans", "trace_id", "result_type"):
        assert last[name] == trace[name]


@pytest.mark.parametrize(
    ("result", "expected"),
    [
        (None, [None]),
        (0, [0]),
        ("单条文本", ["单条文本"]),
        ({"message": "原样"}, [{"message": "原样"}]),
        ({"data": "abc"}, ["abc"]),
        ({"data": []}, []),
        ({"result_type": "scalar", "data": [123, "NaN"]}, [[123, "NaN"]]),
        ({"result_type": "string", "data": [123, "text"]}, [[123, "text"]]),
        ({"result_type": "scalar", "data": [], "truncated": True}, []),
        ({"source": "mcp", "content": "ok"}, ["ok"]),
        ({"data": [{"values": [[1, "0"], [2, "1"]]}]}, [{"values": [[1, "0"], [2, "1"]]}]),
    ],
)
def test_atomic_records(result: JsonValue, expected: list[JsonValue]) -> None:
    """不会按字符串字符、样本元素或矩阵时间点拆分单条数据。"""
    page = read(result, limit=1)
    assert page["data"] == expected and page["count"] == page["total"] == len(expected)
    assert read(result, offset=1)["count"] == 0


def test_byte_limit_does_not_split_records_or_change_original_truncation() -> None:
    """来源和分页信息也占用字节，放不下时只保留整条记录。"""
    first = "结账" * 1350
    result = {"data": [first, first], "truncated": False}
    assert json_size(result) <= MAX_RESULT_BYTES
    page = read(result)
    assert page["data"] == [first] and page["count"] == 1
    assert page["page_truncated"] and page["has_more"] and not page["truncated"]
    assert read(result, offset=1)["data"] == [first]
    oversized = read({"source": "mcp", "content": "查" * 8192})
    assert oversized["page_truncated"] and oversized["count"] == 0 and oversized["total"] == 1


@pytest.mark.parametrize(
    "arguments",
    [
        {},
        {"evidence_id": "E000"},
        {"evidence_id": "e001"},
        {"evidence_id": "E0001"},
        {"evidence_id": "private-marker"},
        {"evidence_id": "E001", "offset": -1},
        {"evidence_id": "E001", "offset": True},
        {"evidence_id": "E001", "limit": 51},
        {"evidence_id": "E001", "limit": 0},
        {"evidence_id": "E001", "limit": "2"},
        {"evidence_id": "E001", "extra": 0},
    ],
)
def test_invalid_reads_do_not_enter_tool(arguments: dict[str, Any]) -> None:
    """格式和类型错误不计执行次数；格式正确但不存在的编号由读取工具拒绝。"""
    stats = ExecutionStats()
    registry = ToolRegistry([ReadEvidence(EvidenceStore())], stats=stats)
    invalid = ToolCall(name="read_evidence", tool_call_id="bad", arguments=arguments)
    missing = ToolCall(
        name="read_evidence", tool_call_id="missing", arguments={"evidence_id": "E1000"}
    )
    results = registry.execute_batch([invalid, missing])
    assert [r.tool_call_id for r in results] == ["bad", "missing"]
    assert all(r.error_code == "invalid_arguments" for r in results)
    assert "private-marker" not in str(results)
    assert stats.tool_call_count == 2 and stats.tool_execution_count == 1


@pytest.mark.parametrize("enabled", [False, True])
def test_injected_reader_cannot_carry_evidence_into_new_run(enabled: bool) -> None:
    """从命令级注册器派生时，即使手动注入旧入口也不能跨调查读取。"""
    previous = EvidenceStore()
    identifier = save(previous, "previous")
    registry = ToolRegistry([ReadEvidence(previous)], evidence_enabled=enabled)
    call = ToolCall(
        name="read_evidence", tool_call_id="read", arguments={"evidence_id": identifier}
    )
    model = FakeLLM(Message(role="assistant", tool_calls=[call]))
    result = AgentLoop(model, registry=registry, max_steps=1).run("复核")
    feedback = result.messages[-1].tool_result
    assert feedback and feedback.error_code == ("invalid_arguments" if enabled else "unknown_tool")
    assert result.evidence_index == [] and "previous" not in result.model_dump_json()


def test_reader_conflict_and_error_protocol() -> None:
    """同名工具不能覆盖读取入口，错误回填不能携带证据编号。"""
    registry = ToolRegistry([FakeTool({}, name="read_evidence")], evidence_enabled=True)
    with pytest.raises(ValueError, match="重复.*read_evidence"):
        AgentLoop(FakeLLM(), registry=registry).run("调查")
    assert registry.list_names() == ["read_evidence"]
    with pytest.raises(ValueError, match="evidence_enabled"):
        ToolRegistry(evidence_enabled=1)
    with pytest.raises(ValidationError):
        ToolResult(
            tool_call_id="bad",
            status="error",
            error_code="execution_error",
            error="失败",
            evidence_id="E001",
        )


def test_same_batch_visibility_duplicate_reads_and_last_round() -> None:
    """同批不能预读，最后一轮照常保存。复用调用标识或复用循环均不串号。"""

    class Source(FakeTool):
        """声明可保存结果的本地测试替身。"""

        provides_evidence = True

    def query(service: str) -> ToolCall:
        """特意在不同轮次复用同一调用 ID。"""
        return ToolCall(name="lookup", tool_call_id="query", arguments={"service": service})

    def reader(i: int) -> ToolCall:
        """补齐默认值前参数不同，补齐后应当判为相同。"""
        options = {"offset": 0, "limit": 10} if i % 2 else {}
        return ToolCall(
            name="read_evidence", tool_call_id=str(i), arguments={"evidence_id": "E001", **options}
        )

    first = Message(
        role="assistant",
        tool_calls=[
            query("order"),
            reader(0),
            ToolCall(name="get_current_time", tool_call_id="now"),
        ],
    )
    last = Message(role="assistant", tool_calls=[*(reader(i) for i in range(4)), query("payment")])
    model = FakeLLM(
        first,
        last,
        Message(role="assistant", tool_calls=[query("payment")]),
        Message(role="assistant", content="完成"),
    )
    source = Source({"order": "one", "payment": "two"}, name="lookup")
    registry = ToolRegistry([source, GetCurrentTime()], evidence_enabled=True)
    agent = AgentLoop(model, registry=registry, max_steps=2)
    result = agent.run("第一轮调查")
    assert result.stop_reason == "max_steps"
    feedback = [msg.tool_result for msg in result.messages if msg.tool_result]
    assert feedback[1].error_code == "invalid_arguments"
    assert [r.evidence_id for r in feedback] == ["E001", *([None] * 6), "E002"]
    assert all(r.result["data"] == ["one"] for r in feedback[3:6])
    assert feedback[6].error_code == "duplicate_call"
    assert result.tool_call_count == 8 and result.stats.tool_execution_count == 7
    assert result.stats.context_rounds[-1].message_count == len(result.messages) - 6
    assert [row["round_number"] for row in result.evidence_index] == [1, 2]
    assert [row["tool_call_id"] for row in result.evidence_index] == ["query", "query"]
    assert result.get_evidence("E002").result == "two"
    feedback[0].result = "修改历史"
    following = agent.run("第二轮调查")
    assert following.get_evidence("E001").result == "two"
    assert following.get_evidence("E002") is None
    assert result.get_evidence("E001").result == "one"
