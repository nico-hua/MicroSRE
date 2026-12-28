"""提交并校验当前调查的结构化报告。"""

from typing import Any

from pydantic import BaseModel, JsonValue

from microsre.diagnosis.evidence import EvidenceStore
from microsre.diagnosis.report import DiagnosisReport
from microsre.tools.base import Tool, ToolArgumentError


class SubmitReport(Tool):
    """按当前调查的证据编号校验结构化诊断报告。"""

    name = "submit_report"
    description = (
        "单独提交符合定义的报告，只引用当前会话的证据编号。"
        "成功后结束本次执行，失败时按提示修正或补充证据。"
    )
    parameters: type[BaseModel] = DiagnosisReport

    def __init__(self, store: EvidenceStore | None = None) -> None:
        """应用级工具仅提供定义，进入调查时绑定当前会话证据库。"""
        self._store = store

    def execute(self, arguments: dict[str, Any]) -> JsonValue:
        """返回报告对象，引用无效时只给出固定提示，不传递原始异常内容。"""
        report = DiagnosisReport.model_validate(arguments)
        available = self._store.ids() if self._store is not None else set()
        try:
            report.validate_references(available)
        except ValueError as exc:
            raise ToolArgumentError(
                hint="报告引用了不存在的证据编号，请核对正文和引用列表，先查询取证再引用当前会话已有的编号。"
            ) from exc
        return report.model_dump(mode="json")
