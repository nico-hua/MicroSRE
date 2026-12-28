"""离线验证三种终止工具的参数、返回格式和安全边界。"""

from typing import Any

import pytest
from pydantic import ValidationError

from microsre.diagnosis.evidence import EvidenceStore
from microsre.diagnosis.report import DiagnosisReport
from microsre.tools.base import ToolArgumentError, describe_tool
from microsre.tools.builtin.ask_user import AskUser, Clarification
from microsre.tools.builtin.reply_to_user import ReplyParams, ReplyToUser
from microsre.tools.builtin.submit_report import SubmitReport


def _report(**changes: object) -> dict[str, Any]:
    """构造无需引用观测数据即可提交的证据不足报告。"""
    return {
        "assessment": "insufficient_evidence",
        "summary": "缺少样本",
        "affected_services": [],
        "findings": [],
        "hypotheses": [],
        "propagation": [],
        "pending_checks": ["核对流量"],
        "recommendations": [],
        **changes,
    }


def test_terminal_tools_expose_the_parameter_models_directly() -> None:
    """模型直接提交报告、澄清或回复字段，无需嵌套对象或编码 JSON。"""
    for tool, name, params in (
        (SubmitReport(), "submit_report", DiagnosisReport),
        (AskUser(), "ask_user", Clarification),
        (ReplyToUser(), "reply_to_user", ReplyParams),
    ):
        definition = describe_tool(tool)
        assert definition["name"] == name
        assert definition["parameters"] == params.model_json_schema()
        assert not getattr(tool, "provides_evidence", False)
    options = Clarification.model_json_schema()["properties"]["options"]
    assert options["minItems"] == 2 and options["maxItems"] == 5
    assert options["uniqueItems"] is True


def test_submit_report_checks_the_current_store_at_execution() -> None:
    """装配后取得的证据可用于提交，其他会话和未绑定证据库的工具不可复用。"""
    store = EvidenceStore()
    submit = SubmitReport()
    store.save(tool_name="query_loki", tool_call_id="logs", round_number=1, result=[])
    report = _report(
        assessment="anomaly_detected",
        summary=" 结账异常 ",
        findings=[{"description": "下游超时", "evidence_ids": ["E001"]}],
    )
    assert submit.execute(report, evidence_store=store) == report | {"summary": "结账异常"}
    for other in (EvidenceStore(), None):
        with pytest.raises(ToolArgumentError) as error:
            submit.execute(report, evidence_store=other)
        assert error.value.hint and "E001" not in error.value.hint


def test_submit_report_without_evidence_allows_pending_checks_but_no_references() -> None:
    """没有证据时可以说明信息不足，正文引用同样须通过编号校验。"""
    submit = SubmitReport()
    assert submit.execute(_report(summary="日志 token=private-marker")) == _report(
        summary="日志 token=[已隐藏]"
    )
    with pytest.raises(ToolArgumentError) as error:
        submit.execute(_report(summary="参考 E999"))
    assert error.value.hint and "E999" not in error.value.hint
    with pytest.raises(ValidationError):
        submit.execute({"report": _report()})


def test_ask_user_returns_cleaned_question_and_options() -> None:
    """允许不带问号的一项澄清，正常的 Token 统计与服务名不视为索取凭据。"""
    assert AskUser().execute(
        {"question": " \x1b[32m请选择要核对的指标\x1b[0m\n", "options": [" Token 用量", "耗时\x00"]}
    ) == {"question": "请选择要核对的指标", "options": ["Token 用量", "耗时"]}
    data = {
        "question": "哪个服务异常？",
        "options": ["auth", "gateway", "order", "payment", "其他"],
    }
    assert AskUser().execute(data) == data


@pytest.mark.parametrize(
    "changes",
    [
        {"question": " \u202e\x00 "},
        {"question": False},
        {"question": "哪个服务？\n什么时段?"},
        {"question": "哪个服务？什么时段"},
        {"question": "？"},
        {"options": ["只有一项"]},
        {"options": list("123456")},
        {"options": ["a", " "]},
        {"options": ["a", " \x1b[31ma\x1b[0m "]},
        {"options": ["a", 2]},
        {"options": ("a", "b")},
        {"extra": "其他"},
    ],
)
def test_invalid_clarification(changes: dict[str, object]) -> None:
    """检查单个问题、选项数量、清理后唯一性和严格参数类型。"""
    with pytest.raises(ValidationError):
        Clarification.model_validate({"question": "哪个服务？", "options": ["a", "b"]} | changes)


@pytest.mark.parametrize(
    "request_text",
    [
        "请提供数据库密码",
        "请输入访问令牌",
        "发送私钥",
        "验证码是多少？",
        "Paste your API Key",
        "Share the access_token",
        "What is your PASSWORD?",
        "提交 Authorization 请求头",
        "请输入ＡＰＩ－ＫＥＹ",
    ],
)
def test_sensitive_questions_and_options_are_rejected(request_text: str) -> None:
    """同一请求出现在问题或选项中都要拒绝，校验错误不回显文本。"""
    for data in (
        {"question": request_text, "options": ["是", "否"]},
        {"question": "请选择下一步", "options": [request_text, "跳过"]},
    ):
        with pytest.raises(ValidationError) as error:
            Clarification.model_validate(data)
        assert request_text not in str(error.value)


def test_reply_returns_clean_text() -> None:
    """直接返回脱敏后的消息字符串，保留内部换行。"""
    assert ReplyToUser().execute({"message": " \x00核对\npassword=private-marker "}) == (
        "核对\npassword=[已隐藏]"
    )


@pytest.mark.parametrize(
    "arguments",
    [{}, {"message": "\x00\n "}, {"message": False}, {"message": "收到", "extra": True}],
)
def test_reply_requires_only_a_nonempty_message(arguments: dict[str, Any]) -> None:
    """严格限制回复的字段和类型，清理后仍需可读内容。"""
    with pytest.raises(ValidationError):
        ReplyParams.model_validate(arguments)
