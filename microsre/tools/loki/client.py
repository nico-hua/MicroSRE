"""只访问 Loki 范围查询接口，验证响应并隔离远端错误信息。"""

import json
import re
from typing import Any, NoReturn

from microsre.tools.base import ToolArgumentError
from microsre.tools.common.http import ReadOnlyClient
from microsre.tools.common.results import valid_labels, valid_matrix_series


class LokiResponseError(RuntimeError):
    """响应过大、协议错误或返回了不支持的数据类型。"""


class LokiAPIError(RuntimeError):
    """Loki 或上游 HTTP 服务拒绝了请求。"""


def _raise_error(status: int, kind: str, detail: str) -> NoReturn:
    """Loki 可能返回纯文本或 JSON 错误，模型只接收本地固定提示。"""
    detail = detail.lower()
    if kind == "timeout" or any(
        marker in detail
        for marker in ("context deadline exceeded", "query timed out", "query timeout")
    ):
        raise TimeoutError
    if status in (400, 422) or 200 <= status < 300:
        if kind in ("bad_data", "invalid_argument", "parse", "parse_error") or any(
            marker in detail
            for marker in (
                "parse error",
                "syntax error",
                "invalid query",
                "invalid parameter",
                "invalid regexp",
                "invalid logql",
                "invalid selector",
            )
        ):
            raise ToolArgumentError(
                hint="检查 LogQL 的标签选择器、引号、管道和聚合窗口，修正后再查询。"
            )
    raise LokiAPIError


def _valid_stream(row: object) -> bool:
    """纳秒时间戳须为十进制字符串，可选第三项为 Loki 结构化元数据。"""
    if not isinstance(row, dict) or not valid_labels(row.get("stream")):
        return False
    entries = row.get("values")
    if not isinstance(entries, list):
        return False
    return all(
        isinstance(entry, list)
        and len(entry) in (2, 3)
        and isinstance(entry[0], str)
        and re.fullmatch(r"[0-9]{1,19}", entry[0])
        and int(entry[0]) < 2**63
        and isinstance(entry[1], str)
        and (len(entry) == 2 or isinstance(entry[2], dict))
        for entry in entries
    )


def _query_data(status: int, body: bytes) -> dict[str, Any]:
    """只接受成功的日志流和聚合矩阵，空数组也必须有明确类型。"""
    try:
        payload = json.loads(body.decode("utf-8"))
    except (ValueError, RecursionError):
        if not 200 <= status < 300:
            _raise_error(status, "", body.decode("utf-8", errors="replace"))
        raise LokiResponseError from None
    if isinstance(payload, dict) and (payload.get("status") == "error" or not 200 <= status < 300):
        _raise_error(status, payload.get("errorType", ""), str(payload.get("error", "")))
    if not 200 <= status < 300:
        raise LokiAPIError
    if not isinstance(payload, dict) or payload.get("status") != "success":
        raise LokiResponseError
    data = payload.get("data")
    if not isinstance(data, dict) or not isinstance(data.get("result"), list):
        raise LokiResponseError
    kind = data.get("resultType")
    if kind not in ("streams", "matrix"):
        raise LokiResponseError
    validate = _valid_stream if kind == "streams" else valid_matrix_series
    if not all(validate(row) for row in data["result"]):
        raise LokiResponseError
    return data


class LokiClient(ReadOnlyClient):
    """复用命令内的同步连接池，每次调用独立构造 LogQL 查询参数。"""

    response_error = LokiResponseError

    def query_range(
        self,
        *,
        query: str,
        start: str,
        end: str,
        limit: int,
        direction: str,
        step_seconds: int,
        timeout_seconds: float,
    ) -> dict[str, Any]:
        """由 Loki 解析表达式，日志使用 limit 和 direction，聚合使用 step。"""
        params = {
            "query": query,
            "start": start,
            "end": end,
            "limit": str(limit),
            "direction": direction,
            "step": str(step_seconds),
        }
        status, body = self._request("loki/api/v1/query_range", params, timeout_seconds)
        return _query_data(status, body)
