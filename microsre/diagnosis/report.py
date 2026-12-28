"""结构化故障诊断报告及调查范围内的证据引用校验。"""

import re
from collections.abc import Iterator
from typing import Annotated, Literal, Self

from pydantic import (
    AfterValidator,
    BaseModel,
    BeforeValidator,
    ConfigDict,
    Field,
    model_validator,
)

from microsre.diagnosis.evidence import EVIDENCE_ID_PATTERN
from microsre.tools.base import ToolArgumentError
from microsre.tools.common.sanitize import CleanText, clean_string_input

_REPORT_CONFIG = ConfigDict(
    strict=True,
    extra="forbid",
    hide_input_in_errors=True,
    str_strip_whitespace=True,
    # 调用方可能在组装报告前改动了已验证条目的列表，嵌套传入时须重新检查。
    revalidate_instances="always",
)
# 中文可以紧邻编号，英文标识符中的一段数字则不作为独立引用。
_TEXT_REFERENCE = re.compile(r"(?<![A-Za-z0-9])E[0-9]{3,}(?![A-Za-z0-9])")


def _unique_ids(ids: list[str]) -> list[str]:
    """在编号规范化后检查同一条引用列表，跨事实或传播步骤允许复用。"""
    if len(ids) != len(set(ids)):
        raise ToolArgumentError(hint="同一引用列表中的证据编号不能重复")
    return ids


_EvidenceID = Annotated[str, Field(pattern=EVIDENCE_ID_PATTERN)]
_EvidenceIDs = Annotated[
    list[_EvidenceID],
    Field(min_length=1, json_schema_extra={"uniqueItems": True}),
    AfterValidator(_unique_ids),
]


class EvidenceClaim(BaseModel):
    """由一条或多条证据支持的检查事实或判断依据。"""

    model_config = _REPORT_CONFIG

    description: CleanText
    evidence_ids: _EvidenceIDs


class RootCauseHypothesis(BaseModel):
    """有证据支持的候选根因，保留反证及尚未消解的冲突。"""

    model_config = _REPORT_CONFIG

    description: CleanText
    supporting_evidence: list[EvidenceClaim] = Field(min_length=1)
    counter_evidence: list[EvidenceClaim]


class PropagationStep(BaseModel):
    """按故障影响方向记录一跳传播，方向可能与业务请求相反。"""

    model_config = _REPORT_CONFIG

    source: CleanText = Field(description="异常来源")
    target: CleanText = Field(description="受到影响的服务或组件")
    description: CleanText
    evidence_ids: _EvidenceIDs


def _references(value: object) -> Iterator[str]:
    """逐字段扫描编号和自由文本，避免 JSON 转义改变换行等引用边界。"""
    if isinstance(value, str):
        yield from _TEXT_REFERENCE.findall(value)
    elif isinstance(value, BaseModel):
        for _, field in value:
            yield from _references(field)
    elif isinstance(value, list):
        for item in value:
            yield from _references(item)


class DiagnosisReport(BaseModel):
    """单次调查范围内的诊断结论、依据和建议，仅保存证据编号。"""

    model_config = _REPORT_CONFIG

    assessment: Annotated[
        Literal["anomaly_detected", "no_anomaly_observed", "insufficient_evidence"],
        BeforeValidator(clean_string_input),
        Field(description="发现异常、已调查范围内未观察到异常，或证据不足以判断"),
    ]
    summary: CleanText
    affected_services: list[CleanText]
    findings: list[EvidenceClaim] = Field(description="除证据不足外，至少提供一项检查事实")
    hypotheses: list[RootCauseHypothesis] = Field(description="按调查优先级从高到低排列")
    propagation: list[PropagationStep]
    pending_checks: list[CleanText] = Field(description="待确认事项或具体核实方法")
    recommendations: list[CleanText]

    @model_validator(mode="after")
    def validate_assessment(self) -> Self:
        """异常与未见异常都需要检查事实，证据不足时必须指出如何继续核实。"""
        if self.assessment == "insufficient_evidence":
            if not self.pending_checks:
                raise ToolArgumentError(
                    hint="证据不足时必须提供待确认事项或核实方法（pending_checks）"
                )
        elif not self.findings:
            raise ToolArgumentError(
                hint="判断是否观察到异常必须提供有证据支持的检查事实（findings）"
            )
        return self

    def references(self) -> set[str]:
        """汇总所有结构化引用和报告文本中显式提到的证据编号。"""
        return set(_references(self))

    def validate_references(self, available_evidence_ids: set[str]) -> None:
        """仅校验本次调查能否按编号追溯证据，不判断证据能否支持结论。"""
        unknown = self.references() - available_evidence_ids
        if unknown:
            raise ValueError("报告引用了本次调查中不存在的证据编号：" + "、".join(sorted(unknown)))
