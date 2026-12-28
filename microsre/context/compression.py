"""只在可按原始偏移复核时，为模型构造确定性的工具结果视图。"""

import math
import re
from decimal import Decimal, InvalidOperation
from typing import Any

from microsre.agent.messages import ToolResult
from microsre.context.stats import estimate_tool_tokens
from microsre.context.tokens import HeuristicTokenEstimator, TokenEstimator
from microsre.diagnosis.evidence import EvidenceStore
from microsre.tools.builtin.read_evidence import evidence_page
from microsre.tools.common.results import (
    MAX_RESULT_BYTES,
    json_size,
    valid_labels,
    valid_matrix_series,
    valid_sample,
)

_ERROR = re.compile(r"\b(?:error|fatal|critical|panic|exception)\b", re.IGNORECASE)


def _representatives(size: int, priority: list[float] | None = None) -> list[int]:
    """优先保留关键信息，其余名额在首尾之间均匀取样，最后恢复原始顺序。"""
    count = min(5, (size + 1) // 2)
    scores = priority or [0] * size
    anchors = {i * (size - 1) // max(count - 1, 1) for i in range(count)}
    ranked = sorted(range(size), key=lambda i: (scores[i], i in anchors), reverse=True)
    return sorted(ranked[:count])


def _series(row: dict[str, Any], offset: int) -> dict[str, Any]:
    """保留完整样本对，极值仅比较有限数值，并列时取最先出现的样本。"""
    samples = row["values"]
    low = high = None
    for index, (_, value) in enumerate(samples):
        number = Decimal(value)
        if not number.is_finite():
            continue
        if low is None or number < low[0]:
            low = (number, index)
        if high is None or number > high[0]:
            high = (number, index)
    # 首末点可能本身就是极值，遗漏量按不同样本位置计算。
    shown = {0, len(samples) - 1} if samples else set()
    shown.update(item[1] for item in (low, high) if item is not None)
    return {
        "offset": offset,
        "metric": row["metric"],
        "sample_count": len(samples),
        "omitted_samples": len(samples) - len(shown),
        "first": samples[0] if samples else None,
        "last": samples[-1] if samples else None,
        "min": samples[low[1]] if low is not None else None,
        "max": samples[high[1]] if high is not None else None,
    }


def _log_priority(row: dict[str, Any]) -> int:
    """按已有错误标记选择日志，不从缺失字段推断业务状态。"""
    line = row["line"]
    if isinstance(line, str) and _ERROR.search(line):
        return 1
    for fields in (line, row["labels"], row.get("metadata")):
        if not isinstance(fields, dict):
            continue
        if (
            fields.get("error_code")
            or _ERROR.fullmatch(str(fields.get("level", fields.get("severity", ""))))
            or re.fullmatch(r"[45][0-9]{2}", str(fields.get("status_code", fields.get("status"))))
        ):
            return 1
    return 0


def _trace_path(rows: list[dict[str, Any]]) -> list[int]:
    """从后往前传播错误路径，保留所有根及所选 Span 在快照中的全部祖先。"""
    positions = {row["span_id"]: i for i, row in enumerate(rows)}
    if len(positions) != len(rows):
        raise ValueError("重复的 Span 标识")
    keep: set[int] = set()
    for i in reversed(range(len(rows))):
        row = rows[i]
        if not row["span_id"] or not isinstance(row["attributes"], dict):
            raise ValueError("Span 结构无效")
        parent = positions.get(row["parent_span_id"])
        if parent is not None and parent >= i:
            raise ValueError("Span 顺序无效")
        if parent is None or row["status"] == "ERROR" or row["attributes"].get("error.type"):
            keep.add(i)
        if i in keep and parent is not None:
            keep.add(parent)
    return sorted(keep)


def _container_priority(row: dict[str, Any]) -> int:
    """按当前异常、曾经退出或重启、其他运行实例的顺序选取快照。"""
    if row["state"] != "running" or row["health"] == "unhealthy" or row["oom_killed"]:
        return 2
    return int(bool(row["restart_count"] or row["exit_code"] or row.get("finished_at")))


def _event_priority(row: dict[str, Any]) -> int:
    """优先保留异常退出和健康变化，再保留启停等生命周期事件。"""
    if row["event"] in ("oom", "die", "kill") or row.get("health") == "unhealthy":
        return 2
    return int(row["event"] in ("start", "stop", "restart", "destroy", "health_status"))


def _summarize(name: str, payload: dict[str, Any], rows: list[Any]) -> list[dict[str, Any]] | None:
    """同时核对本地工具名、来源及实际类型，未知结构不做通用裁剪。"""
    signature = name, payload.get("source"), payload.get("result_type")
    size = len(rows)
    if signature == ("list_metrics", "prometheus", None):
        if not all(isinstance(item, str) for item in rows):
            return None
        return [{"offset": i, "name": rows[i]} for i in _representatives(size)]
    if not all(isinstance(row, dict) and "offset" not in row for row in rows):
        return None

    match signature:
        case ("query_prometheus", "prometheus", "matrix") | ("query_loki", "loki", "matrix"):
            if not all(valid_matrix_series(row) for row in rows):
                return None
            return [_series(row, i) for i, row in enumerate(rows)]
        case ("query_prometheus", "prometheus", "vector"):
            if not all(
                row.keys() == {"metric", "value"}
                and valid_labels(row["metric"])
                and valid_sample(row["value"])
                for row in rows
            ):
                return None
            selected = _representatives(size)
        case ("query_loki", "loki", "streams"):
            if not all(
                row["timestamp_ns"] and valid_labels(row["labels"]) and "line" in row
                for row in rows
            ):
                return None
            selected = _representatives(size, [_log_priority(row) for row in rows])
        case ("search_traces", "tempo", "traces"):
            if not all(row["trace_id"] and math.isfinite(row["duration_ms"]) for row in rows):
                return None
            selected = _representatives(size, [row["duration_ms"] for row in rows])
        case ("get_trace", "tempo", "trace"):
            selected = _trace_path(rows)
        case ("get_containers", "docker", "containers"):
            if not all(row["container_id"] for row in rows):
                return None
            selected = _representatives(size, [_container_priority(row) for row in rows])
        case ("get_container_events", "docker", "container_events"):
            if not all(row["container_id"] and row["timestamp"] for row in rows):
                return None
            selected = _representatives(size, [_event_priority(row) for row in rows])
        case _:
            return None
    return [rows[i] | {"offset": i} for i in selected]


class ToolResultCompressor:
    """使用本次调查的证据与估算器，只替换可复核且确实节省输入的成功结果。"""

    def __init__(
        self,
        threshold_tokens: int,
        evidence_store: EvidenceStore,
        token_estimator: TokenEstimator | None = None,
    ) -> None:
        """阈值按单条模型工具消息计量，等于阈值时不尝试压缩。"""
        if type(threshold_tokens) is not int or threshold_tokens <= 0:
            raise ValueError("工具结果压缩阈值必须为正整数")
        self.threshold_tokens = threshold_tokens
        self._store = evidence_store
        self._estimator = (
            token_estimator if token_estimator is not None else HeuristicTokenEstimator()
        )

    def compress(
        self, tool_name: str, result: ToolResult, *, original_tokens: int | None = None
    ) -> tuple[ToolResult, int]:
        """返回发送版本及其估算量。允许调用方复用按相同协议得到的原始计数。"""
        before = original_tokens
        if before is None:
            before = estimate_tool_tokens(result, self._estimator)
        if before <= self.threshold_tokens or result.status != "success" or not result.evidence_id:
            return result, before
        entry = self._store.get(result.evidence_id)
        if (
            entry is None
            or entry.tool_name != tool_name
            or entry.tool_call_id != result.tool_call_id
            or not isinstance(entry.result, dict)
            or entry.result != result.result
        ):
            return result, before

        payload = entry.result
        key = "metrics" if tool_name == "list_metrics" else "data"
        rows = payload.get(key)
        if (
            not isinstance(rows, list)
            or not rows
            or type(payload.get("count")) is not int
            or payload["count"] != len(rows)
            or "compressed" in payload
        ):
            return result, before
        try:
            shown = _summarize(tool_name, payload, rows)
            if not shown:
                return result, before
            summary = payload | {
                key: shown,
                "compressed": True,
                "shown_count": len(shown),
                "omitted_count": len(rows) - len(shown),
            }
            if json_size(summary) > MAX_RESULT_BYTES:
                return result, before
            candidate = result.model_copy(update={"result": summary})
            after = estimate_tool_tokens(candidate, self._estimator)
            if after >= before:
                return result, before
            # 使用读取工具相同的分页封装，单条记录连同来源、页码等元数据必须放得下。
            if any(evidence_page(entry, i, 1)["data"] != [row] for i, row in enumerate(rows)):
                return result, before
        except (KeyError, TypeError, ValueError, InvalidOperation, OverflowError):
            # 外部返回结构不受支持时保留原消息，压缩失败不应中断调查。
            return result, before
        return candidate, after
