"""限制外部服务能送入模型和终端的文本与结构化数据。"""

import json
from copy import deepcopy
from typing import Any

from pydantic import JsonValue
from referencing import Resource
from referencing.jsonschema import DRAFT202012, SchemaResource

from microsre.tools.common.sanitize import SENSITIVE_FIELD, clean_text, redact

_RESULT_LIMIT = 8192


def safe_content(value: Any) -> tuple[JsonValue, bool]:
    """优先保留结构，超出上限时仅提供已脱敏的文本预览。"""
    content = redact(value)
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
                node[key] = redact(node[key])
        for name, field in node.get("properties", {}).items():
            if SENSITIVE_FIELD.search(name) and isinstance(field, dict):
                field.pop("default", None)
                field.pop("examples", None)
        pending.extend(resource.subresources())
    return result
