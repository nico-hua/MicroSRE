"""校验调查范围的澄清请求，不直接进行用户交互。"""

import re
from typing import Annotated, Any
from unicodedata import normalize

from pydantic import AfterValidator, BaseModel, Field, JsonValue, field_validator

from microsre.tools.base import Tool, ToolArgumentError
from microsre.tools.common.sanitize import CleanText

# 澄清面向用户，连没有附值的凭据名称也要检查。保留常用的模型用量和限流术语。
_SENSITIVE = re.compile(
    r"密码|口令|密钥|秘钥|私钥|令牌(?!桶)|验证码|凭据|凭证|幂等键|"
    r"password|passwd|pwd|passphrase|apikey|accesskey|privatekey|secret|credentials?|"
    r"token(?!用量|数量|计数|统计|预算|消耗|usage|count|budget|izer)|"
    r"authorization|bearer|cookie|sessionid|verificationcode|idempotencykey",
    re.IGNORECASE,
)


def _check_clarification_text(value: str) -> str:
    """问题和选项使用同样的检查，兼顾全角字符和常见凭据名称的分隔方式。"""
    compact = re.sub(r"[\s_\-\u200b]+", "", normalize("NFKC", value))
    if _SENSITIVE.search(compact):
        raise ToolArgumentError(hint="问题和选项都不得索取凭据或其他敏感信息。")
    return value


_ClarificationText = Annotated[CleanText, AfterValidator(_check_clarification_text)]


class Clarification(BaseModel, extra="forbid", strict=True, hide_input_in_errors=True):
    """向用户确认一个影响调查的关键信息，并提供可选答案。"""

    question: _ClarificationText
    options: list[_ClarificationText] = Field(
        min_length=2, max_length=5, json_schema_extra={"uniqueItems": True}
    )

    @field_validator("question")
    @classmethod
    def single_question(cls, question: str) -> str:
        """拦截明显的连问，同时允许用“请选择”等祈使句请求澄清。"""
        if sum(bool(part.strip()) for part in re.split(r"[?？]", question)) != 1:
            raise ToolArgumentError(hint="一次只能询问一个关键问题。")
        return question

    @field_validator("options")
    @classmethod
    def distinct_options(cls, options: list[str]) -> list[str]:
        """按用户看到的清理后文本检查重复选项。"""
        if len(set(options)) != len(options):
            raise ToolArgumentError(hint="请提供不重复的选项。")
        return options


class AskUser(Tool):
    """返回需要用户确认的一个问题和备选答案。"""

    name = "ask_user"
    description = (
        "单独询问一个关键问题，提供 2 至 5 个不同选项，禁止索取敏感信息。"
        "成功后等待下次输入编号或自由文本。"
    )
    parameters: type[BaseModel] = Clarification

    def execute(self, arguments: dict[str, Any]) -> JsonValue:
        """只返回清理后的问题与选项，不读取用户输入。"""
        return Clarification.model_validate(arguments).model_dump(mode="json")
