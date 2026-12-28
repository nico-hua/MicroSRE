"""在当前会话内复核已有结果，不访问原始数据源。"""

from typing import Any

from pydantic import BaseModel, Field, JsonValue

from microsre.diagnosis.evidence import EVIDENCE_ID_PATTERN, Evidence, EvidenceStore
from microsre.tools.base import Tool, ToolArgumentError
from microsre.tools.common.results import MAX_RESULT_BYTES, json_size
from microsre.tools.common.time import format_time


class ReadEvidenceParams(BaseModel, extra="forbid", strict=True):
    """只接受当前会话的证据编号和按记录计数的分页参数。"""

    evidence_id: str = Field(pattern=EVIDENCE_ID_PATTERN, description="已返回的证据编号，如 E001")
    offset: int = Field(default=0, ge=0, description="从第几条记录开始，首条为 0")
    limit: int = Field(default=10, ge=1, le=50, description="最多读取的完整记录数")


def _records(result: JsonValue) -> list[JsonValue]:
    """分页单位是整条日志、序列、Span 或名称，标量样本对不可拆开。"""
    if isinstance(result, dict):
        if "data" in result:
            data = result["data"]
            if result.get("result_type") in ("scalar", "string"):
                return [] if data == [] else [data]
            return data if isinstance(data, list) else [data]
        if isinstance(metrics := result.get("metrics"), list):
            return metrics
        if result.get("source") == "mcp":
            result = result["content"]
    return result if isinstance(result, list) else [result]


def evidence_page(entry: Evidence, offset: int, limit: int) -> dict[str, JsonValue]:
    """保留查询范围及原始完整性信息，另行标记本页是否受字节上限影响。"""
    result = entry.result
    records = _records(result)
    data: list[JsonValue] = []
    page: dict[str, JsonValue] = {
        "evidence_id": entry.evidence_id,
        "tool_name": entry.tool_name,
        "round_number": entry.round_number,
        "collected_at": format_time(entry.collected_at),
        "truncated": False,
        "offset": offset,
        "limit": limit,
        "total": len(records),
        "count": limit,
        "has_more": False,
        "page_truncated": False,
        "data": data,
    }
    if isinstance(result, dict):
        for key in (
            "source",
            "result_type",
            "start",
            "end",
            "time",
            "step_seconds",
            "observed_at",
            "project",
            "history_limited",
            "trace_id",
            "found",
            "partial",
            "total_spans",
            "server",
            "tool",
            "truncated",
        ):
            if key in result:
                page[key] = result[key]

    # count 先按上限占位，布尔值 false 比 true 长，保证填写实际值后不会超限。
    available = MAX_RESULT_BYTES - json_size(page)
    if available < 0:
        raise ValueError("证据来源信息超过读取上限")
    for record in records[offset : offset + limit]:
        available -= json_size(record) + bool(data)
        if available < 0:
            page["page_truncated"] = True
            break
        data.append(record)
    page["count"] = len(data)
    page["has_more"] = offset + len(data) < len(records)
    return page


class ReadEvidence(Tool):
    """读取当前会话中此前批次已经保存的查询结果。"""

    name = "read_evidence"
    description = (
        "按 evidence_id 复核已保存的查询快照，不刷新外部数据。data 为完整记录列表。"
        "truncated 指原查询截断，无法补回。has_more 表示还有记录，按 count 推进 offset。"
        "page_truncated 指本页受大小限制；若 count=0 则该条过大，请跳过该条。"
    )
    parameters: type[BaseModel] = ReadEvidenceParams
    supports_concurrency = True

    def __init__(self, store: EvidenceStore | None = None) -> None:
        """应用级注册只提供工具定义，开始调查时再绑定当前会话的证据库。"""
        self._store = store

    def execute(self, arguments: dict[str, Any]) -> JsonValue:
        """只允许读取已生成的编号，缺失时提示核对编号，不回显输入。"""
        params = ReadEvidenceParams.model_validate(arguments)
        entry = self._store.get(params.evidence_id) if self._store is not None else None
        if entry is None:
            raise ToolArgumentError(hint="当前会话中没有该证据，请核对已返回的 evidence_id。")
        return evidence_page(entry, params.offset, params.limit)
