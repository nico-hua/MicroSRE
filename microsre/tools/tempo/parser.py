"""解析 Tempo 搜索摘要与 OTLP JSON，按调用关系组织可供诊断的字段。"""

import base64
import re
from collections import defaultdict
from typing import Any

from microsre.tools.base import ToolArgumentError
from microsre.tools.common.sanitize import clean_text

_ATTRIBUTES = {
    "http.request.method",
    "http.route",
    "http.response.status_code",
    "server.address",
    "db.system.name",
    "db.operation.name",
    "error.type",
}
_KINDS = ("UNSPECIFIED", "INTERNAL", "SERVER", "CLIENT", "PRODUCER", "CONSUMER")
_STATUSES = ("UNSET", "OK", "ERROR")


class TempoResponseError(RuntimeError):
    """响应结构或父子关系无效，异常中不携带外部数据。"""


def validate_trace_id(value: str) -> str:
    """限制请求路径的唯一变量，禁止零标识和非十六进制输入。"""
    if not re.fullmatch(r"[0-9a-fA-F]{32}", value) or not int(value, 16):
        raise ToolArgumentError(hint="trace_id 必须是非全零的 32 位十六进制字符串。")
    return value.lower()


def _identifier(value: object, size: int = 8, *, search: bool = False) -> str:
    """搜索与详情的 ID 编码可能不同，按固定字节宽度解码并保留前导零。"""
    if not isinstance(value, str):
        raise TempoResponseError
    # Tempo 2.9 的搜索结果会省略十六进制 ID 的前导零，详情和模型输入仍要求定长。
    if search and len(value) < size * 2 and re.fullmatch("[0-9a-fA-F]+", value):
        value = value.zfill(size * 2)
    if len(value) == size * 2 and re.fullmatch("[0-9a-fA-F]+", value):
        raw = bytes.fromhex(value)
    else:
        try:
            raw = base64.b64decode(value, validate=True)
        except ValueError:
            raise TempoResponseError from None
    if len(raw) != size or not any(raw):
        raise TempoResponseError
    return raw.hex()


def _uint(value: object) -> int:
    """按无符号整数读取纳秒字段，不经过浮点时间戳。"""
    if isinstance(value, str) and re.fullmatch("[0-9]{1,20}", value):
        value = int(value)
    if type(value) is not int or not 0 <= value < 2**64:
        raise TempoResponseError
    return value


def _text(value: object) -> str:
    """清理外部名称、凭据和地址，舍弃多行明细与查询串。"""
    if not isinstance(value, str):
        raise TempoResponseError
    text = clean_text(value).partition("\n")[0].partition("?")[0]
    text = re.sub(r"(?i)\b[a-z][a-z0-9+.-]*://\S+", "[已隐藏]", text)
    # 部分埋点会把 SQL 直接作为操作名，不能把语句中的参数带入模型上下文。
    return re.sub(
        r"(?i)\b(SELECT|INSERT|UPDATE|DELETE\s+FROM|WITH|CALL|EXEC(?:UTE)?|MERGE|REPLACE)"
        r"\b(?=\s|\(|/\*).*",
        r"\1 [已隐藏]",
        text,
    )


def _objects(value: object) -> list[dict[str, Any]]:
    """拒绝将缺失字段、错误对象或异常元素当成空列表。"""
    if not isinstance(value, list) or not all(isinstance(item, dict) for item in value):
        raise TempoResponseError
    return value


def _attributes(source: dict[str, Any], allowed: set[str]) -> dict[str, Any]:
    """仅投影允许的单值属性，不复制事件、状态说明或 SQL 等原始负载。"""
    result: dict[str, Any] = {}
    for attr in _objects(source.get("attributes", [])):
        key = attr.get("key")
        if not isinstance(key, str) or key not in allowed:
            continue
        value = attr.get("value")
        if not isinstance(value, dict):
            raise TempoResponseError
        if "stringValue" in value:
            result[key] = _text(value["stringValue"])
        elif key == "http.response.status_code" and "intValue" in value:
            result[key] = _uint(value["intValue"])
    return result


def _enum(value: object, prefix: str, names: tuple[str, ...]) -> str:
    """兼容 OTLP 枚举的数字和符号表示。"""
    if type(value) is int and 0 <= value < len(names):
        return names[value]
    if isinstance(value, str) and value.removeprefix(prefix) in names:
        return value.removeprefix(prefix)
    raise TempoResponseError


def search_summary(trace: dict[str, Any]) -> dict[str, Any]:
    """仅返回匹配示例，避免重复读取 Tempo 兼容字段 spanSet。"""
    groups = trace.get("spanSets")
    if groups is None:
        groups = [trace["spanSet"]] if "spanSet" in trace else []
    matches = []
    for group in _objects(groups):
        for span in _objects(group.get("spans", [])):
            match: dict[str, Any] = {
                "span_id": _identifier(span.get("spanID"), search=True),
                "name": _text(span.get("name", "")) or None,
                "start_time_ns": str(_uint(span.get("startTimeUnixNano"))),
                "duration_ms": _uint(span.get("durationNanos", 0)) / 1_000_000,
            }
            # 搜索响应可能只有选择器命中的属性，没有操作名。
            attributes = _attributes(span, _ATTRIBUTES | {"service.name", "status"})
            if attributes:
                match["attributes"] = attributes
            matches.append(match)
    return {
        "trace_id": _identifier(trace.get("traceID"), 16, search=True),
        "root_service": _text(trace.get("rootServiceName", "")) or None,
        "root_name": _text(trace.get("rootTraceName", "")) or None,
        "start_time_ns": str(_uint(trace.get("startTimeUnixNano"))),
        "duration_ms": _uint(trace.get("durationMs", 0)),
        "matched_spans": matches,
    }


def _span(row: dict[str, Any], trace_id: str, service: str | None) -> dict[str, Any]:
    """从同一条 Trace 中提取 Span，首尾时间先相减再转毫秒。"""
    start = _uint(row.get("startTimeUnixNano"))
    end = _uint(row.get("endTimeUnixNano"))
    status = row.get("status", {})
    if (
        end < start
        or not isinstance(status, dict)
        or _identifier(row.get("traceId"), 16) != trace_id
    ):
        raise TempoResponseError
    parent = row.get("parentSpanId", "")
    return {
        "span_id": _identifier(row.get("spanId")),
        "parent_span_id": _identifier(parent) if parent != "" else None,
        "service": service,
        "name": _text(row.get("name")),
        "kind": _enum(row.get("kind", 0), "SPAN_KIND_", _KINDS),
        "start_time_ns": str(start),
        "duration_ms": (end - start) / 1_000_000,
        "status": _enum(status.get("code", 0), "STATUS_CODE_", _STATUSES),
        "attributes": _attributes(row, _ATTRIBUTES),
    }


def parse_trace(batches: list[dict[str, Any]], trace_id: str) -> tuple[list[dict[str, Any]], bool]:
    """按开始时间稳定排列兄弟节点，迭代遍历整片森林，避免深链递归溢出。"""
    spans: dict[str, dict[str, Any]] = {}
    for batch in batches:
        resource = batch.get("resource", {})
        if not isinstance(resource, dict):
            raise TempoResponseError
        service = _attributes(resource, {"service.name"}).get("service.name")
        for scope in _objects(batch.get("scopeSpans")):
            for row in _objects(scope.get("spans")):
                span = _span(row, trace_id, service)
                if span["span_id"] in spans:
                    raise TempoResponseError
                spans[span["span_id"]] = span

    children: dict[str | None, list[dict[str, Any]]] = defaultdict(list)
    partial = False
    for span in sorted(spans.values(), key=lambda s: int(s["start_time_ns"])):
        parent = span["parent_span_id"]
        # 父节点未返回时保留原始父 ID，将这棵子树作为独立入口。
        if parent is not None and parent not in spans:
            partial = True
            parent = None
        children[parent].append(span)

    ordered = []
    stack = [(root, 0) for root in reversed(children[None])]
    while stack:
        span, depth = stack.pop()
        span["depth"] = depth
        ordered.append(span)
        stack.extend((child, depth + 1) for child in reversed(children[span["span_id"]]))
    # 每个节点只有一个父指针。未能从任一入口访问的分量必然含环。
    if len(ordered) != len(spans):
        raise TempoResponseError
    return ordered, partial or len(children[None]) != 1
