"""按调查保存查询结果，索引与模型历史分开管理。"""

from datetime import UTC, datetime
from typing import Any

from pydantic import BaseModel, Field, JsonValue

from microsre.tools.common.sanitize import redact

# 最少三位，超过 999 后继续递增，不允许零号或额外的前导零。
EVIDENCE_ID_PATTERN = r"^E(?:00[1-9]|0[1-9][0-9]|[1-9][0-9]{2,})$"


class Evidence(BaseModel, frozen=True):
    """一次成功查询的来源与结果快照，采集时间为整批回填时的 UTC 时间。"""

    evidence_id: str = Field(pattern=EVIDENCE_ID_PATTERN)
    tool_name: str
    tool_call_id: str
    round_number: int = Field(ge=1)
    collected_at: datetime
    result: JsonValue = Field(repr=False)


class EvidenceStore:
    """只在批次完成后写入，执行工具期间允许多个线程读取已完成批次。"""

    def __init__(self) -> None:
        """从空索引开始，编号在当前调查内唯一。"""
        self._entries: dict[str, Evidence] = {}

    def save(
        self, *, tool_name: str, tool_call_id: str, round_number: int, result: JsonValue
    ) -> str:
        """仅接收数据源工具已限量的结果，递归脱敏并隔离嵌套容器。"""
        evidence_id = f"E{len(self._entries) + 1:03d}"
        self._entries[evidence_id] = Evidence(
            evidence_id=evidence_id,
            tool_name=tool_name,
            tool_call_id=tool_call_id,
            round_number=round_number,
            collected_at=datetime.now(UTC),
            result=redact(result),
        )
        return evidence_id

    def __contains__(self, evidence_id: str) -> bool:
        """校验引用是否属于本次调查，无需读取或复制证据正文。"""
        return evidence_id in self._entries

    def ids(self) -> set[str]:
        """提供当前证据编号的独立集合，供报告校验引用范围。"""
        return set(self._entries)

    def get(self, evidence_id: str) -> Evidence | None:
        """返回独立副本，调用者修改嵌套字段不会影响下一次读取。"""
        entry = self._entries.get(evidence_id)
        return entry.model_copy(deep=True) if entry is not None else None

    def index(self) -> list[dict[str, Any]]:
        """按编号返回来源和采集时间，不复制或暴露结果正文。"""
        return [
            entry.model_dump(mode="json", exclude={"result"}) for entry in self._entries.values()
        ]
