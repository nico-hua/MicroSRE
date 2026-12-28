"""从各数据源实际返回的记录结构核对压缩后的选择、原始偏移和完整性标志。"""

from typing import Any

from microsre.agent.messages import ToolResult
from microsre.context.compression import ToolResultCompressor
from microsre.diagnosis.evidence import EvidenceStore
from microsre.tools.builtin.read_evidence import ReadEvidence

START = "2026-01-01T00:00:00Z"
END = "2026-01-01T00:01:00Z"
START_NS = 1767225600000000000


def _selected(
    name: str, source: str, kind: str, rows: list[dict[str, Any]], **metadata: Any
) -> set[int]:
    """核对保留记录的内容与顺序，并用原始偏移回读每条省略记录。"""
    fields = {"source": source, "result_type": kind, "count": len(rows), **metadata}
    payload = {**fields, "data": rows}
    store = EvidenceStore()
    eid = store.save(tool_name=name, tool_call_id="call", round_number=1, result=payload)
    original = ToolResult(tool_call_id="call", status="success", evidence_id=eid, result=payload)
    compressor = ToolResultCompressor(threshold_tokens=1, evidence_store=store)
    reply, tokens = compressor.compress(name, original)
    assert tokens > 0 and (reply, tokens) == compressor.compress(name, original)
    assert (reply.tool_call_id, reply.status, reply.evidence_id) == ("call", "success", eid)
    result = reply.result
    assert isinstance(result, dict) and result["compressed"] is True
    assert all(result[key] == value for key, value in fields.items())
    shown = result["data"]
    offsets = [row["offset"] for row in shown]
    assert offsets == sorted(set(offsets))
    assert all(type(i) is int and 0 <= i < len(rows) for i in offsets)
    assert 0 < result["shown_count"] == len(shown) < len(rows)
    assert result["omitted_count"] == len(rows) - len(shown)
    assert shown == [rows[i] | {"offset": i} for i in offsets]
    assert original.result == store.get(eid).result == payload
    reader = ReadEvidence(store)
    for i in set(range(len(rows))) - set(offsets):
        page = reader.execute({"evidence_id": eid, "offset": i, "limit": 1})
        assert page["data"] == [rows[i]] and page["page_truncated"] is False
    return set(offsets)


def test_loki_retains_error_lines_and_correlation_fields() -> None:
    """纯文本错误、HTTP 失败和结构化异常都应优先于一般日志，保留关联标识。"""
    logs: list[dict[str, Any]] = [
        {
            "timestamp_ns": str(START_NS + i),
            "labels": {"service_name": "order"},
            "line": {"status_code": 200, "request_id": f"req-{i}"},
        }
        for i in range(12)
    ]
    logs[3]["line"]["status_code"] = 503
    logs[6]["line"] = {
        "request_id": "req-6",
        "error_code": "downstream_unavailable",
        "trace_id": "a" * 32,
        "span_id": "b" * 16,
    }
    logs[8]["line"] = "ERROR connection refused"
    logs[8]["metadata"] = {"trace_id": "c" * 32, "span_id": "d" * 16}
    offsets = _selected("query_loki", "loki", "streams", logs, start=START, end=END, truncated=True)
    assert {3, 6, 8} <= offsets


def test_tempo_search_keeps_slow_trace_and_matches() -> None:
    """耗时最大的调用链位于中间，保留其根操作、标识和匹配 Span。"""
    rows = [
        {
            "trace_id": f"{i + 1:032x}",
            "root_service": "gateway",
            "root_name": "POST /checkout",
            "duration_ms": 910 if i == 7 else 10 + i,
            "start_time_ns": str(START_NS + i),
            "matched_spans": [
                {
                    "span_id": f"{i + 1:016x}",
                    "name": "POST /orders",
                    "start_time_ns": str(START_NS + i + 1),
                    "duration_ms": 3,
                }
            ],
        }
        for i in range(12)
    ]
    assert 7 in _selected(
        "search_traces", "tempo", "traces", rows, start=START, end=END, truncated=False
    )


def test_tempo_trace_keeps_error_path_and_roots() -> None:
    """双根调用树中的错误孙节点及其未报错的父节点必须一起保留。"""
    spans = []
    for i in range(12):
        root = i in (0, 11)
        spans.append(
            {
                "span_id": f"{i + 1:016x}",
                "parent_span_id": None if root else f"{8 if i == 8 else 1:016x}",
                "depth": 0 if root else (2 if i == 8 else 1),
                "service": "gateway" if root else "order",
                "name": "POST /checkout" if root else "POST /orders",
                "kind": "SERVER" if root or i == 8 else "CLIENT",
                "start_time_ns": str(START_NS + i),
                "duration_ms": 90 - i,
                "status": "ERROR" if i == 8 else "UNSET",
                "attributes": {"error.type": "timeout"} if i == 8 else {},
            }
        )
    offsets = _selected(
        "get_trace",
        "tempo",
        "trace",
        spans,
        trace_id="1" * 32,
        partial=True,
        found=True,
        total_spans=14,
        truncated=True,
    )
    assert {0, 7, 8, 11} <= offsets


def _container(i: int) -> dict[str, str]:
    """同一服务的不同实例分别保留身份。"""
    return {"container_id": f"{i + 1:064x}", "name": f"lab-order-{i + 1}", "service": "order"}


def test_docker_snapshot_keeps_unhealthy_exited_and_restarted_instances() -> None:
    """运行中但健康检查失败或发生过重启的实例仍值得保留。"""
    rows: list[dict[str, Any]] = [
        {
            **_container(i),
            "state": "running",
            "health": "healthy",
            "restart_count": 0,
            "exit_code": None,
            "oom_killed": False,
            "started_at": START,
            "finished_at": None,
        }
        for i in range(12)
    ]
    rows[3]["health"] = "unhealthy"
    rows[6].update(state="exited", health=None, exit_code=137, oom_killed=True, finished_at=END)
    rows[8]["restart_count"] = 2
    assert {3, 6, 8} <= _selected(
        "get_containers",
        "docker",
        "containers",
        rows,
        project="lab",
        observed_at=END,
        truncated=False,
    )


def test_docker_events_keep_oom_and_exit_in_original_order() -> None:
    """保留历史事件时间、退出码和同一容器身份，历史有限与截断彼此独立。"""
    rows: list[dict[str, Any]] = [
        {
            **_container(i),
            "timestamp": f"2026-01-01T00:00:{30 - i:02d}Z",
            "event": "create",
            "exit_code": None,
            "signal": None,
            "health": None,
        }
        for i in range(12)
    ]
    rows[5].update(**_container(10), event="die", exit_code=137)
    rows[6].update(**_container(10), event="oom")
    assert {5, 6} <= _selected(
        "get_container_events",
        "docker",
        "container_events",
        rows,
        project="lab",
        start=START,
        end=END,
        history_limited=True,
        truncated=False,
    )
