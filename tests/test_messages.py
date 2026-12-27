"""消息协议的角色约束和工具结果校验。"""

import pytest
from pydantic import ValidationError

from microsre.agent.messages import AgentResult, Message, ToolCall, ToolResult


@pytest.mark.parametrize(
    ("reason", "fields"),
    [
        ("final_answer", {}),
        ("reply_to_user", {"final_answer": " "}),
        ("ask_user", {"final_answer": "问题"}),
        ("submit_report", {"terminal_error": "拒绝"}),
        ("max_steps", {"final_answer": "中间说明"}),
        ("terminal_error", {"terminal_error": "拒绝", "final_answer": "回答"}),
        (
            "reply_to_user",
            {
                "final_answer": "回答",
                "clarification": {"question": "选择地区", "options": ["东", "西"]},
            },
        ),
    ],
)
def test_agent_result_requires_one_matching_response(
    reason: str, fields: dict[str, object]
) -> None:
    """调查结果不能缺少目标字段、回传空白内容或同时提供多个输出。"""
    with pytest.raises(ValidationError, match="调查输出"):
        AgentResult.model_validate(
            {
                "stop_reason": reason,
                "messages": [],
                "model_call_count": 1,
                "tool_call_count": 0,
                **fields,
            }
        )


def test_tool_call_requires_an_id() -> None:
    """空标识无法匹配对应的工具结果。"""
    with pytest.raises(ValidationError, match="tool_call_id"):
        ToolCall(tool_call_id="", name="fake_logs")


def test_only_assistant_can_request_tools() -> None:
    """普通用户消息不能伪装成模型的工具请求。"""
    call = ToolCall(tool_call_id="logs-1", name="fake_logs")
    with pytest.raises(ValidationError):
        Message(role="user", content="查询日志", tool_calls=[call])


def test_call_ids_must_be_unique_in_one_turn() -> None:
    """同一批的重复标识会使多个结果的归属不明确。"""
    call = ToolCall(tool_call_id="logs-1", name="fake_logs")
    with pytest.raises(ValidationError):
        Message(role="assistant", tool_calls=[call, call])


def test_tool_message_requires_a_structured_result() -> None:
    """只有工具消息可以携带执行结果，纯文本不足以标识调用。"""
    result = ToolResult(tool_call_id="logs-1", status="success", result="OK")
    with pytest.raises(ValidationError):
        Message(role="tool", content="OK")
    with pytest.raises(ValidationError):
        Message(role="assistant", content="OK", tool_result=result)


def test_assistant_needs_an_answer_or_tool_calls() -> None:
    """空回复不能被当作完成调查。"""
    with pytest.raises(ValidationError):
        Message(role="assistant", content="  ")


def test_tool_result_separates_errors_from_success() -> None:
    """成功可返回空值，失败必须提供错误且不能混入成功结果。"""
    assert ToolResult(tool_call_id="a", status="success", result=None).result is None
    with pytest.raises(ValidationError):
        ToolResult(tool_call_id="b", status="error")
    with pytest.raises(ValidationError):
        ToolResult(tool_call_id="c", status="success", error="执行失败")
    with pytest.raises(ValidationError):
        ToolResult(
            tool_call_id="d",
            status="error",
            result="OK",
            error_code="execution_error",
            error="执行失败",
        )
