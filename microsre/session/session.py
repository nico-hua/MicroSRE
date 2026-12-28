"""默认会话的数据结构及历史完整性检查。"""

from datetime import UTC, datetime, timedelta
from typing import Literal, Self

from pydantic import AwareDatetime, BaseModel, Field, PrivateAttr, model_validator

from microsre.agent.messages import TERMINAL_RECEIPTS, Message
from microsre.context.compactor import InvestigationSummary
from microsre.diagnosis.evidence import Evidence


def _now() -> datetime:
    """生成带时区的 UTC 时间。"""
    return datetime.now(UTC)


class Session(BaseModel, strict=True, extra="forbid", hide_input_in_errors=True):
    """只保存完整交互、摘要位置和独立证据，边界不计临时系统提示词。"""

    version: Literal[1] = 1
    created_at: AwareDatetime = Field(default_factory=_now)
    updated_at: AwareDatetime = Field(default_factory=_now)
    messages: list[Message] = Field(default_factory=list, repr=False)
    summary: InvestigationSummary | None = None
    summary_until: int = Field(default=0, ge=0)
    evidence: list[Evidence] = Field(default_factory=list, repr=False)
    # 只在内存中跟踪读取时的文件版本，防止其他命令的更新被覆盖。
    _revision: bytes | None = PrivateAttr(default=None)

    @model_validator(mode="after")
    def validate_history(self) -> Self:
        """检查消息批次、证据来源与摘要边界，不通过重放工具修复历史。"""
        if any(t.utcoffset() != timedelta(0) for t in (self.created_at, self.updated_at)):
            raise ValueError("会话时间必须为 UTC")
        if self.updated_at < self.created_at:
            raise ValueError("会话更新时间无效")
        if self.summary_until > len(self.messages) or bool(self.summary_until) != bool(
            self.summary
        ):
            raise ValueError("摘要边界无效")
        if self.messages and self.messages[0].role != "user":
            raise ValueError("会话首条消息必须来自用户")
        index = 0
        sources: list[tuple[str, str, str]] = []
        covered: set[str] = set()
        while index < len(self.messages):
            message = self.messages[index]
            if message.role not in ("user", "assistant"):
                raise ValueError("会话包含系统消息或孤立的工具消息")
            index += 1
            for call in message.tool_calls:
                if index >= len(self.messages) or index == self.summary_until:
                    raise ValueError("会话或摘要拆分了工具批次")
                result = self.messages[index].tool_result
                if result is None or result.tool_call_id != call.tool_call_id:
                    raise ValueError("工具结果与调用不匹配")
                if (
                    index + 1 == self.summary_until
                    and call.name == "ask_user"
                    and result.result == TERMINAL_RECEIPTS["ask_user"]
                ):
                    raise ValueError("摘要边界不能使澄清回答失去问题和选项")
                if result.evidence_id:
                    sources.append((result.evidence_id, call.name, call.tool_call_id))
                    if index < self.summary_until:
                        covered.add(result.evidence_id)
                index += 1
        if len(sources) != len(self.evidence):
            raise ValueError("证据快照数量不匹配")
        for number, (source, item) in enumerate(zip(sources, self.evidence, strict=True), 1):
            if (
                source != (item.evidence_id, item.tool_name, item.tool_call_id)
                or item.evidence_id != f"E{number:03d}"
                or item.collected_at.utcoffset() != timedelta(0)
                or not item.tool_name.strip()
                or not item.tool_call_id.strip()
            ):
                raise ValueError("证据编号、来源或时间无效")
        if self.summary and not self.summary.references() <= covered:
            raise ValueError("摘要引用了覆盖范围外的证据")
        return self
