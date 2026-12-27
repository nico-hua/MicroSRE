"""仅访问固定的 Tempo 搜索接口和 JSON 调用链详情接口。"""

import json
from typing import Any

from microsre.tools.base import ToolArgumentError
from microsre.tools.common.http import ReadOnlyClient
from microsre.tools.tempo.parser import TempoResponseError, validate_trace_id


def _rows(status: int, body: bytes, field: str) -> list[dict[str, Any]]:
    """只识别可安全分类的错误，不向模型透传响应正文。"""
    if status != 200:
        message = body[:1024].lower()
        if status >= 500 and b"context deadline exceeded" in message:
            raise TimeoutError
        if (
            field == "traces"
            and status in (400, 422)
            and any(
                marker in message
                for marker in (b"invalid traceql", b"parse error", b"syntax error")
            )
        ):
            raise ToolArgumentError(hint="请检查 TraceQL 的选择器、属性作用域和表达式语法。")
        raise TempoResponseError
    try:
        payload = json.loads(body.decode("utf-8"))
    except (ValueError, RecursionError):
        raise TempoResponseError from None
    if not isinstance(payload, dict) or "error" in payload:
        raise TempoResponseError
    rows = payload.get(field)
    if not isinstance(rows, list) or not all(isinstance(row, dict) for row in rows):
        raise TempoResponseError
    return rows


class TempoClient(ReadOnlyClient):
    """同一命令中的搜索和详情查询共享线程安全的连接池。"""

    response_error = TempoResponseError

    def search(
        self, *, query: str, start: int, end: int, limit: int, timeout_seconds: float
    ) -> list[dict[str, Any]]:
        """将 TraceQL 原样交给 Tempo 解析，起止时间使用 Unix 秒。"""
        params = {"q": query, "start": str(start), "end": str(end), "limit": str(limit)}
        status, body = self._request("api/search", params, timeout_seconds)
        return _rows(status, body, "traces")

    def get_trace(self, trace_id: str, *, timeout_seconds: float) -> list[dict[str, Any]] | None:
        """固定路径中仅允许合法 Trace ID，单独处理尚未找到的调用链。"""
        path = "api/traces/" + validate_trace_id(trace_id)
        status, body = self._request(path, {}, timeout_seconds)
        if status == 404:
            return None
        return _rows(status, body, "batches")
