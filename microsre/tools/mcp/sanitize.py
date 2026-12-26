"""限制外部服务能送入模型和终端的文本与结构化数据。"""

import json
import re
from copy import deepcopy
from typing import Any

from pydantic import JsonValue
from referencing import Resource
from referencing.jsonschema import DRAFT202012, SchemaResource

_HIDDEN = "[已隐藏]"
_SENSITIVE = re.compile(
    r"api[ _-]?key|token|secret|password|passwd|authorization|cookie|private[ _-]?key", re.I
)
_CREDENTIAL = re.compile(
    rf"""(?i)((?:{_SENSITIVE.pattern})["']?\s*[:=]\s*(?:bearer\s+|basic\s+)?"""
    r"""|\b(?:bearer|basic)\s+)(?:"[^"\n]*(?:"|$)|'[^'\n]*(?:'|$)|[^\s,}]+)"""
)
_RESULT_LIMIT = 8192


def clean_text(text: str) -> str:
    """移除控制序列和常见凭据，保留文本换行。"""
    text = re.sub(r"\x1b\[[0-?]*[ -/]*[@-~]", "", text)
    text = re.sub(r"[\x00-\x09\x0b-\x1f\x7f-\x9f\u202a-\u202e\u2066-\u2069]", " ", text)
    text = _CREDENTIAL.sub(r"\1" + _HIDDEN, text)
    text = re.sub(r"(?i)(https?://)[^/\s@]+@", r"\1" + _HIDDEN + "@", text)
    return re.sub(r"\bsk-[a-zA-Z0-9_-]{8,}", _HIDDEN, text)


def _redact(value: Any) -> JsonValue:
    """递归遮盖凭据字段和文本中的凭据，不修改 SDK 响应。"""
    if isinstance(value, dict):
        return {
            clean_text(key): _HIDDEN if _SENSITIVE.search(key) else _redact(item)
            for key, item in value.items()
        }
    if isinstance(value, list):
        return [_redact(item) for item in value]
    return clean_text(value) if isinstance(value, str) else value


def safe_content(value: Any) -> tuple[JsonValue, bool]:
    """优先保留结构，超出上限时仅提供已脱敏的文本预览。"""
    content = _redact(value)
    text = (
        content
        if isinstance(content, str)
        else json.dumps(content, ensure_ascii=False, allow_nan=False)
    )
    if len(text) > _RESULT_LIMIT:
        return text[:_RESULT_LIMIT], True
    return content, False


def safe_schema(schema: dict[str, Any]) -> dict[str, Any]:
    """只处理 Schema 中的说明性注解，避免误改同名参数、枚举和其他约束。"""
    result = deepcopy(schema)
    if len(json.dumps(result, ensure_ascii=False, allow_nan=False)) > 65536:
        raise ValueError("工具参数 Schema 过大")
    root: SchemaResource = Resource.from_contents(result, default_specification=DRAFT202012)
    pending = [root]
    while pending:
        resource = pending.pop()
        node = resource.contents
        if not isinstance(node, dict):
            continue
        for key in ("description", "title", "$comment"):
            if isinstance(node.get(key), str):
                node[key] = clean_text(node[key])[:512]
        for key in ("examples", "default"):
            if key in node:
                node[key] = _redact(node[key])
        for name, field in node.get("properties", {}).items():
            if _SENSITIVE.search(name) and isinstance(field, dict):
                field.pop("default", None)
                field.pop("examples", None)
        pending.extend(resource.subresources())
    return result
