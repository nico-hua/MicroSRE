"""离线验证诊断报告的结构、文本安全和调查内证据引用。"""

import pytest
from pydantic import ValidationError

from microsre.diagnosis.evidence import EvidenceStore
from microsre.diagnosis.report import (
    DiagnosisReport,
    EvidenceClaim,
    PropagationStep,
    RootCauseHypothesis,
)


def _report(**changes: object) -> DiagnosisReport:
    """默认只确认异常，允许单独替换字段以核对各项约束。"""
    data = {
        "assessment": "anomaly_detected",
        "summary": "结账出现 5xx",
        "affected_services": ["gateway"],
        "findings": [{"description": "结账错误率升高", "evidence_ids": ["E001"]}],
        "hypotheses": [],
        "propagation": [],
        "pending_checks": [],
        "recommendations": [],
    }
    return DiagnosisReport.model_validate(data | changes)


def test_report_round_trip_preserves_hypotheses_and_propagation() -> None:
    """区分候选根因的支持和反驳证据，允许同一证据用于多个判断。"""
    report = _report(
        affected_services=["payment", "order", "gateway"],
        hypotheses=[
            RootCauseHypothesis(
                description="支付存储间歇不可达",
                supporting_evidence=[
                    EvidenceClaim(description="写入超时", evidence_ids=["E002", "E003"])
                ],
                counter_evidence=[EvidenceClaim(description="探测可达", evidence_ids=["E004"])],
            ),
            RootCauseHypothesis(
                description="支付服务负载过高",
                supporting_evidence=[EvidenceClaim(description="CPU 升高", evidence_ids=["E005"])],
                counter_evidence=[],
            ),
        ],
        propagation=[
            PropagationStep(
                source="payment", target="order", description="支付失败", evidence_ids=["E003"]
            ),
            PropagationStep(
                source="order",
                target="gateway",
                description="向上游返回错误",
                evidence_ids=["E006"],
            ),
        ],
        pending_checks=["核对存储延迟"],
        recommendations=["若确认过载，评估扩容"],
    )
    assert DiagnosisReport.model_validate_json(report.model_dump_json()) == report
    assert DiagnosisReport.model_validate(report.model_dump()) == report
    ids = {"E001", "E002", "E003", "E004", "E005", "E006"}
    assert report.references() == ids
    for missing in ids:
        with pytest.raises(ValueError, match=missing):
            report.validate_references(ids - {missing})


def test_confirmed_observations_use_current_evidence_index() -> None:
    """有观测依据时可以报告未见异常，引用必须能从本次调查中找到。"""
    store = EvidenceStore()
    store.save(tool_name="query_prometheus", tool_call_id="metrics", round_number=1, result=0)
    available = {item["evidence_id"] for item in store.index()}
    report = _report(
        assessment="no_anomaly_observed",
        summary="窗口内未见异常",
        affected_services=[],
        findings=[{"description": "5xx 计数为零", "evidence_ids": ["E001"]}],
    )
    report.validate_references(available)
    other = EvidenceStore()
    with pytest.raises(ValueError, match="E001"):
        report.validate_references({item["evidence_id"] for item in other.index()})


def test_anomaly_can_be_reported_before_identifying_a_cause() -> None:
    """有异常事实即可报告影响，尚无根因依据时不要求填写候选假设。"""
    report = _report(pending_checks=["核实下游调用是否超时"])
    assert report.findings and not report.hypotheses
    report.validate_references({"E001"})


def test_insufficient_evidence_can_report_only_pending_checks() -> None:
    """尚无可引用证据时能说明信息缺口，无需编造发现或建议。"""
    report = _report(
        assessment="insufficient_evidence",
        summary="缺少业务样本",
        affected_services=[],
        findings=[],
        pending_checks=["核实窗口内是否有流量"],
    )
    assert report.references() == set()
    report.validate_references(set())


@pytest.mark.parametrize(
    "changes",
    [
        {"assessment": "unknown"},
        {"findings": []},
        {"assessment": "no_anomaly_observed", "findings": []},
        {"assessment": "insufficient_evidence", "findings": []},
        {"assessment": "insufficient_evidence"},
        {"summary": "\t \u202e"},
        {"summary": b"text"},
        {"affected_services": [" "]},
        {"findings": [{"description": " ", "evidence_ids": ["E001"]}]},
        {"findings": [{"description": "异常", "evidence_ids": ["E001"], "extra": 1}]},
        {"pending_checks": ["\n"]},
        {"recommendations": ("建议",)},
        {"recommendations": [False]},
        {"unexpected": "额外字段"},
    ],
)
def test_invalid_report(changes: dict[str, object]) -> None:
    """拒绝缺少依据的结论、空白文本、隐式类型转换与多余字段。"""
    with pytest.raises(ValidationError):
        _report(**changes)


def test_hypothesis_requires_support() -> None:
    """反驳证据不能替代支持该假设的观测。"""
    with pytest.raises(ValidationError):
        RootCauseHypothesis(
            description="服务停机",
            supporting_evidence=[],
            counter_evidence=[EvidenceClaim(description="探针成功", evidence_ids=["E001"])],
        )


def test_nested_claim_is_revalidated_when_assembling_report() -> None:
    """已构造的事实被修改后，不能携带空引用列表进入报告。"""
    claim = EvidenceClaim(description="支付超时", evidence_ids=["E001"])
    claim.evidence_ids.clear()
    with pytest.raises(ValidationError):
        _report(findings=[claim])


@pytest.mark.parametrize(
    "ids",
    [
        [],
        ["E001", "E001"],
        ["E001", " E001 "],
        ["E000"],
        ["E01"],
        ["E0001"],
        ["e001"],
        ["E00１"],
        [1],
        ("E001",),
    ],
)
def test_claim_and_step_require_distinct_valid_ids(ids: object) -> None:
    """单个判断或传播步骤都必须显式引用至少一条有效且不重复的证据。"""
    data = {"description": "下游超时", "evidence_ids": ids}
    with pytest.raises(ValidationError):
        EvidenceClaim.model_validate(data)
    with pytest.raises(ValidationError):
        PropagationStep.model_validate(data | {"source": "payment", "target": "order"})


def test_free_text_cannot_bypass_reference_validation() -> None:
    """正文和待核实项中的显式编号也需校验，英文标识符内部数字不算引用。"""
    report = _report(
        summary="依据E001和 E002，关联工单 CASE008",
        findings=[{"description": "日志见 [E003]", "evidence_ids": ["E001", "E999", "E1000"]}],
        pending_checks=["逐条复核\nE004"],
        recommendations=["根据 E005 排查"],
    )
    ids = {"E001", "E002", "E003", "E004", "E005", "E999", "E1000"}
    assert report.references() == ids
    report.validate_references(ids)
    for missing in ("E002", "E003", "E004", "E005"):
        with pytest.raises(ValueError):
            report.validate_references(ids - {missing})


def test_report_cleans_text_and_hides_invalid_input() -> None:
    """序列化前清理控制字符和凭据，校验失败时也不回显原值。"""
    report = _report(
        summary=" \x1b[31m结账异常\x1b[0m \n",
        affected_services=["\u202epayment\x00"],
        findings=[{"description": "记录 token=private-marker", "evidence_ids": ["E001"]}],
        recommendations=["核对 password=private-marker"],
    )
    assert report.summary == "结账异常"
    assert report.affected_services == ["payment"]
    assert "private-marker" not in report.model_dump_json()
    with pytest.raises(ValidationError) as exc:
        _report(findings=[{"description": "异常", "evidence_ids": ["private-marker"]}])
    assert "private-marker" not in str(exc.value)


def test_schema_requires_all_fields_and_forbids_extras() -> None:
    """包括允许留空的列表在内，所有层级都必须显式给出字段。"""
    for model in (DiagnosisReport, EvidenceClaim, PropagationStep, RootCauseHypothesis):
        schema = model.model_json_schema()
        assert schema["additionalProperties"] is False
        assert set(schema["required"]) == set(schema["properties"])
    for model in (EvidenceClaim, PropagationStep):
        ids = model.model_json_schema()["properties"]["evidence_ids"]
        assert ids["minItems"] == 1 and ids["uniqueItems"] is True
    assert DiagnosisReport.model_json_schema()["properties"]["assessment"]["enum"] == [
        "anomaly_detected",
        "no_anomaly_observed",
        "insufficient_evidence",
    ]
