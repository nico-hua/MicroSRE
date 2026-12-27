"""以经过清理的文本回复结束调查。"""

from typing import Any

from pydantic import BaseModel

from microsre.tools.base import Tool
from microsre.tools.common.sanitize import CleanText


class ReplyParams(BaseModel, extra="forbid", strict=True, hide_input_in_errors=True):
    """普通回复仅包含发给用户的正文。"""

    message: CleanText


class ReplyToUser(Tool):
    """返回无需诊断报告的普通回复。"""

    name = "reply_to_user"
    description = "单独调用以回答非诊断问题并结束调查。"
    parameters: type[BaseModel] = ReplyParams

    def execute(self, arguments: dict[str, Any]) -> str:
        """返回清理后的回复正文。"""
        return ReplyParams.model_validate(arguments).message
