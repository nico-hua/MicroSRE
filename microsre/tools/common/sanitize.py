"""清理来自工具数据源的控制字符、凭据字段和文本中的常见密钥。"""

import re
from typing import Annotated, Any

from pydantic import BeforeValidator, Field, JsonValue

_HIDDEN = "[已隐藏]"
SENSITIVE_FIELD = re.compile(
    r"api[ _-]?key|token|secret|password|passwd|pwd|authorization|cookie|"
    r"private[ _-]?key|access[ _-]?key|idempotency[ _-]?key|session[ _-]?id|"
    r"\bauth\b|credentials?|密码|密钥|秘钥|口令|令牌|私钥",
    re.I,
)
_CREDENTIAL = re.compile(
    rf"""(?i)((?:{SENSITIVE_FIELD.pattern})["']?\s*[:=：]\s*(?:bearer\s+|basic\s+)?"""
    r"""|\b(?:bearer|basic)\s+)(?:"[^"\n]*(?:"|$)|'[^'\n]*(?:'|$)|[^\s,}]+)"""
)


def clean_text(text: str) -> str:
    """移除控制序列和常见凭据，保留文本换行。"""
    text = re.sub(r"\x1b\[[0-?]*[ -/]*[@-~]", "", text)
    text = re.sub(r"[\x00-\x09\x0b-\x1f\x7f-\x9f\u202a-\u202e\u2066-\u2069]", " ", text)
    # 整行遮盖多段 Cookie 和带认证方案的请求头，兼顾 key=value 日志。
    text = re.sub(r"(?i)(\b(?:cookie|authorization)\s*[:=]\s*)[^\n]+", r"\1" + _HIDDEN, text)
    text = _CREDENTIAL.sub(r"\1" + _HIDDEN, text)
    text = re.sub(r"(://)[^/\s@]+@", r"\1" + _HIDDEN + "@", text)
    return re.sub(r"\bsk-[a-zA-Z0-9_-]{8,}", _HIDDEN, text)


def clean_string_input(value: object) -> object:
    """清理面向用户的文本，保留非字符串原类型供 Pydantic 严格校验。"""
    if not isinstance(value, str):
        return value
    # 只过滤面向用户的模型输出，日志与证据正文保留原有语义。
    text = re.sub(r"(?is)<(think|analysis)\b[^>]*>.*?(?:</\1\s*>|\Z)", "", value)
    return clean_text(text).strip()


CleanText = Annotated[str, Field(min_length=1), BeforeValidator(clean_string_input)]


def redact(value: Any) -> JsonValue:
    """递归遮盖凭据字段和文本中的凭据，不修改 SDK 响应。"""
    if isinstance(value, dict):
        return {
            clean_text(key): _HIDDEN if SENSITIVE_FIELD.search(key) else redact(item)
            for key, item in value.items()
        }
    if isinstance(value, list):
        return [redact(item) for item in value]
    return clean_text(value) if isinstance(value, str) else value
