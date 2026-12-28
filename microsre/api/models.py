"""HTTP 消息请求模型。"""

from pydantic import BaseModel, field_validator


class MessageRequest(BaseModel, extra="forbid", strict=True, hide_input_in_errors=True):
    """接受一条非空原始输入，包括数字选项和自由回答。"""

    message: str

    @field_validator("message")
    @classmethod
    def non_blank(cls, value: str) -> str:
        """拒绝空白，保留原有空格和换行。"""
        if not value.strip() or any(0xD800 <= ord(c) <= 0xDFFF for c in value):
            raise ValueError("消息内容无效")
        return value
