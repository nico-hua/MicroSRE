"""一次调查中模型、工具和调用方共享的数据结构。"""

from typing import Any, Literal, Self

from pydantic import BaseModel, Field, JsonValue, PrivateAttr, model_validator

from microsre.agent.stats import ExecutionStats, TokenUsage
from microsre.diagnosis.evidence import EVIDENCE_ID_PATTERN, Evidence, EvidenceStore
from microsre.diagnosis.report import DiagnosisReport
from microsre.tools.builtin.ask_user import Clarification

TerminalAction = Literal["submit_report", "ask_user", "reply_to_user"]
StopReason = Literal["final_answer", "max_steps", TerminalAction]
TERMINAL_RECEIPTS: dict[TerminalAction, str] = {
    "ask_user": "等待用户回复",
    "reply_to_user": "已成功回复用户",
    "submit_report": "诊断报告已成功提交",
}
_OUTPUT_FIELDS: dict[StopReason, str | None] = {
    "final_answer": "final_answer",
    "reply_to_user": "final_answer",
    "submit_report": "report",
    "ask_user": "clarification",
    "max_steps": None,
}
ToolErrorCode = Literal[
    "unknown_tool",
    "invalid_arguments",
    "execution_error",
    "duplicate_call",
    "tool_timeout",
]


class ToolCall(BaseModel, extra="forbid"):
    """模型提出的工具请求，参数由对应工具的参数模型校验。"""

    tool_call_id: str = Field(min_length=1)
    name: str = Field(min_length=1)
    arguments: dict[str, JsonValue] = Field(default_factory=dict)


class ToolResult(BaseModel, extra="forbid"):
    """携带原调用标识的执行结果，失败时提供错误分类和说明。"""

    tool_call_id: str = Field(min_length=1)
    status: Literal["success", "error"]
    result: JsonValue = None
    error_code: ToolErrorCode | None = None
    error: str | None = None
    # 未编号时只省略此字段，保持之前成功和失败消息的 null 字段及序列化顺序。
    evidence_id: str | None = Field(
        default=None, pattern=EVIDENCE_ID_PATTERN, exclude_if=lambda value: value is None
    )

    @model_validator(mode="after")
    def validate_status(self) -> Self:
        """成功时允许空结果，失败时必须有明确的错误分类和说明。"""
        if self.status == "success":
            if self.error_code is not None or self.error is not None:
                raise ValueError("成功结果不能包含错误")
        elif (
            self.result is not None
            or self.evidence_id is not None
            or self.error_code is None
            or not self.error
        ):
            raise ValueError("失败时应仅提供错误分类和说明")
        return self


class Message(BaseModel, extra="forbid"):
    """一条对话消息，助手可请求工具，工具通过结构化结果回复。"""

    role: Literal["system", "user", "assistant", "tool"]
    content: str | None = None
    tool_calls: list[ToolCall] = Field(default_factory=list)
    tool_result: ToolResult | None = None
    usage: TokenUsage | None = None

    @model_validator(mode="after")
    def validate_role(self) -> Self:
        """按角色约束消息内容，保证同一轮的请求可以逐一配对。"""
        if self.usage is not None and self.role != "assistant":
            raise ValueError("只有助手消息可以携带模型用量")
        if self.role == "tool":
            if self.tool_result is None or self.content is not None or self.tool_calls:
                raise ValueError("工具消息只能携带结构化执行结果")
            return self

        if self.tool_result is not None:
            raise ValueError("只有工具消息可以携带执行结果")
        if self.tool_calls:
            if self.role != "assistant":
                raise ValueError("只有助手可以请求工具")
            if len({call.tool_call_id for call in self.tool_calls}) != len(self.tool_calls):
                raise ValueError("同一轮的工具调用标识不能重复")
        elif not self.content or not self.content.strip():
            raise ValueError("没有工具请求时必须提供文本内容")
        return self

    def terminal_record(self, results: list[ToolResult]) -> Self:
        """终止批次保留调用配对和用量，只记录已校验的参数，不保存附言或被拒绝的输入。"""
        calls = []
        for call, result in zip(self.tool_calls, results, strict=True):
            arguments: dict[str, JsonValue] = {}
            if isinstance(result.result, dict):
                arguments = result.result
            elif isinstance(result.result, str):
                arguments = {"message": result.result}
            calls.append(
                ToolCall(tool_call_id=call.tool_call_id, name=call.name, arguments=arguments)
            )
        return self.model_copy(update={"content": None, "tool_calls": calls})


class AgentResult(BaseModel, extra="forbid", hide_input_in_errors=True):
    """按停止原因返回单一结果，同时保留调查记录、统计和证据查询能力。"""

    final_answer: str | None = None
    report: DiagnosisReport | None = None
    clarification: Clarification | None = None
    messages: list[Message]
    model_call_count: int
    tool_call_count: int
    stop_reason: StopReason
    stats: ExecutionStats = Field(default_factory=ExecutionStats)
    _evidence_store: EvidenceStore | None = PrivateAttr(default=None)

    @classmethod
    def from_run(
        cls,
        messages: list[Message],
        stats: ExecutionStats,
        stop_reason: StopReason,
        output: JsonValue,
    ) -> Self:
        """只从本轮回答或工具的执行结果构造输出，不解析历史中的调用参数。"""
        field = _OUTPUT_FIELDS[stop_reason]
        return cls.model_validate(
            {
                "messages": messages,
                "model_call_count": stats.model_call_count,
                "tool_call_count": stats.tool_call_count,
                "stop_reason": stop_reason,
                "stats": stats,
                **({field: output} if field else {}),
            }
        )

    @model_validator(mode="after")
    def validate_output(self) -> Self:
        """停止原因决定唯一允许的非空输出，轮数用尽时没有最终结果。"""
        expected = _OUTPUT_FIELDS[self.stop_reason]
        for field in ("final_answer", "report", "clarification"):
            value = getattr(self, field)
            if (value is not None) != (field == expected):
                raise ValueError("调查输出与停止原因不一致")
            if isinstance(value, str) and not value.strip():
                raise ValueError("调查输出不能为空白")
        return self

    def get_evidence(self, evidence_id: str) -> Evidence | None:
        """读取本次返回时的会话证据副本，未知编号返回 None。"""
        return self._evidence_store.get(evidence_id) if self._evidence_store else None

    @property
    def evidence_index(self) -> list[dict[str, Any]]:
        """返回本次结束时的会话证据索引，不向调用方开放写入接口。"""
        return self._evidence_store.index() if self._evidence_store else []
