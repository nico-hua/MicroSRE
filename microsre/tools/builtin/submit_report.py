"""提交并校验当前调查的结构化报告。"""

from typing import Any

from pydantic import BaseModel, JsonValue

from microsre.diagnosis.evidence import EvidenceStore
from microsre.diagnosis.report import DiagnosisReport
from microsre.tools.base import Tool, ToolArgumentError


class SubmitReport(Tool):
    """按当前调查的证据编号校验结构化诊断报告。"""

    name = "submit_report"
    description = "单独调用以提交诊断报告并结束调查。报告中只能引用本次调查已有的证据编号。"
    parameters: type[BaseModel] = DiagnosisReport

    def __init__(self, store: EvidenceStore | None = None) -> None:
        """绑定本次调查的可选证据库，未启用时没有可引用的编号。"""
        self._store = store

    def execute(self, arguments: dict[str, Any]) -> JsonValue:
        """返回报告对象，引用无效时只给出固定提示，不传递原始异常内容。"""
        report = DiagnosisReport.model_validate(arguments)
        available = self._store.ids() if self._store is not None else set()
        try:
            report.validate_references(available)
        except ValueError as exc:
            raise ToolArgumentError(
                hint="报告引用了未知证据，请核对正文和引用列表，只使用本次调查已有的编号。"
            ) from exc
        return report.model_dump(mode="json")
