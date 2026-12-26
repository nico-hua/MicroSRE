"""限定只读端点、响应大小和错误边界的同步 Prometheus 客户端。"""

import json
import math
import re
from types import TracebackType
from typing import Any, Literal, Self

import httpx

from microsre.tools.base import ToolArgumentError

_MAX_RESPONSE_BYTES = 1024 * 1024
_NUMBER = re.compile(r"NaN|[+-]?Inf|[+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[eE][+-]?[0-9]+)?")


class PrometheusHTTPError(RuntimeError):
    """HTTP 层返回非成功状态，包含拒绝跟随的重定向。"""


class PrometheusAPIError(RuntimeError):
    """Prometheus 在响应中明确报告请求失败。"""


class PrometheusResponseError(RuntimeError):
    """响应超限或不符合 Prometheus 结果协议。"""


class UnsupportedPrometheusResult(PrometheusResponseError):
    """不能无损处理该类型的结果，例如原生直方图样本。"""


def _check_api_error(payload: dict[str, Any], *, promql: bool) -> None:
    """只据远端错误分类选择本地提示，不转发查询片段、响应正文或地址。"""
    kind = payload.get("errorType")
    if kind == "timeout":
        raise TimeoutError
    if promql:
        detail = str(payload.get("error", "")).lower()
        if kind in ("bad_data", "execution", "invalid_argument", "parse"):
            if any(
                marker in detail
                for marker in ("expression type", "expected type", "type mismatch", "must contain")
            ):
                raise ToolArgumentError(
                    hint="检查 PromQL 表达式和函数参数类型。范围查询只接受即时向量或标量，"
                    "直接读取区间向量请使用即时查询。"
                )
            if kind != "execution" or "parse error" in detail:
                raise ToolArgumentError(
                    hint="检查 PromQL 语法、括号、引号、标签匹配及时间参数，修正后再查询。"
                )
    raise PrometheusAPIError


def _read_response(response: httpx.Response, *, promql: bool) -> dict[str, Any]:
    """按实际读取字节数限制响应，不回显远端错误正文或请求地址。"""
    if response.status_code in (408, 504):
        raise TimeoutError
    if response.is_redirect:
        raise PrometheusHTTPError
    # 请求只接受未压缩的 JSON，避免解压缩后才发现数据量超限。
    if response.headers.get("content-encoding", "identity").lower() != "identity":
        raise PrometheusResponseError
    body = bytearray()
    for chunk in response.iter_bytes():
        if len(body) + len(chunk) > _MAX_RESPONSE_BYTES:
            raise PrometheusResponseError
        body.extend(chunk)

    try:
        payload = json.loads(body.decode("utf-8"))
    except (ValueError, RecursionError):
        if not response.is_success:
            raise PrometheusHTTPError from None
        raise PrometheusResponseError from None

    # API 错误也可能随非 2xx 状态返回，例如查询超时对应的 503。
    if isinstance(payload, dict) and payload.get("status") == "error":
        _check_api_error(payload, promql=promql)
    if not response.is_success:
        raise PrometheusHTTPError
    if not isinstance(payload, dict) or payload.get("status") != "success":
        raise PrometheusResponseError
    return payload


def _check_sample(sample: object, *, text: bool = False) -> None:
    """校验时间戳与样本对，数值始终保留原始字符串，包含 NaN 和正负无穷。"""
    if not isinstance(sample, list) or len(sample) != 2:
        raise PrometheusResponseError
    timestamp, value = sample
    if (
        type(timestamp) not in (int, float)
        or not math.isfinite(timestamp)
        or not isinstance(value, str)
        or (not text and not _NUMBER.fullmatch(value))
    ):
        raise PrometheusResponseError


def _query_data(payload: dict[str, Any]) -> dict[str, Any]:
    """按实际类型检查全部结果，不能因本地截断而漏掉不支持的样本。"""
    data = payload.get("data")
    if not isinstance(data, dict) or not isinstance(data.get("result"), list):
        raise PrometheusResponseError
    kind, result = data.get("resultType"), data["result"]
    if kind in ("scalar", "string"):
        _check_sample(result, text=kind == "string")
    elif kind in ("vector", "matrix"):
        key = "value" if kind == "vector" else "values"
        for series in result:
            if not isinstance(series, dict):
                raise PrometheusResponseError
            if "histogram" in series or "histograms" in series:
                raise UnsupportedPrometheusResult
            labels = series.get("metric")
            if (
                set(series) != {"metric", key}
                or not isinstance(labels, dict)
                or not all(isinstance(v, str) for v in labels.values())
                or not isinstance(series[key], list)
            ):
                raise PrometheusResponseError
            if kind == "vector":
                _check_sample(series[key])
            else:
                for point in series[key]:
                    _check_sample(point)
    else:
        raise UnsupportedPrometheusResult
    return data


class PrometheusClient:
    """一次工具加载共用一个连接池，查询参数和超时均按请求传入。"""

    def __init__(self, url: str, *, transport: httpx.BaseTransport | None = None) -> None:
        """只初始化连接池，测试可注入离线传输层。"""
        self._http = httpx.Client(
            base_url=url,
            follow_redirects=False,
            trust_env=False,
            headers={"Accept": "application/json", "Accept-Encoding": "identity"},
            transport=transport,
        )

    def __enter__(self) -> Self:
        """进入命令作用域，无需检查服务连通性。"""
        self._http.__enter__()
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        """在工具执行结束后关闭本次命令的连接池。"""
        self._http.__exit__(exc_type, exc, traceback)

    def _get(
        self,
        endpoint: Literal["label/__name__/values", "query", "query_range"],
        params: dict[str, str],
        timeout_seconds: float,
    ) -> dict[str, Any]:
        """使用相对路径保留反向代理前缀，所有查询参数均由 HTTPX 编码。"""
        promql = endpoint != "label/__name__/values"
        if promql:
            # Prometheus 的 timeout 和 step 均可使用以秒为单位的数值。
            params["timeout"] = str(timeout_seconds)
        try:
            with self._http.stream(
                "GET", f"api/v1/{endpoint}", params=params, timeout=timeout_seconds
            ) as response:
                return _read_response(response, promql=promql)
        except httpx.TimeoutException:
            raise TimeoutError from None
        except (httpx.DecodingError, httpx.RemoteProtocolError):
            raise PrometheusResponseError from None
        except httpx.RequestError:
            raise ConnectionError from None

    def list_metrics(self, *, prefix: str, limit: int, timeout_seconds: float) -> list[str]:
        """仅查询指标名称，保留部署在反向代理路径下的基础地址。"""
        params = {"limit": str(limit)}
        if prefix:
            # 先转义正则元字符，再转义 PromQL 字符串中的引号与反斜杠。
            pattern = json.dumps("^" + re.escape(prefix) + ".*", ensure_ascii=False)
            params["match[]"] = "{__name__=~" + pattern + "}"
        names = self._get("label/__name__/values", params, timeout_seconds).get("data")
        if not isinstance(names, list) or any(
            not isinstance(name, str) or not name.strip() or not name.isprintable()
            for name in names
        ):
            raise PrometheusResponseError
        return names

    def query(self, *, query: str, time: str, limit: int, timeout_seconds: float) -> dict[str, Any]:
        """在指定 UTC 时刻计算 PromQL，结果也可能是区间向量。"""
        params = {"query": query, "time": time, "limit": str(limit)}
        return _query_data(self._get("query", params, timeout_seconds))

    def query_range(
        self,
        *,
        query: str,
        start: str,
        end: str,
        step_seconds: int,
        limit: int,
        timeout_seconds: float,
    ) -> dict[str, Any]:
        """在同一时间轴上按给定步长重复求值，发送一次范围请求。"""
        params = {
            "query": query,
            "start": start,
            "end": end,
            "step": str(step_seconds),
            "limit": str(limit),
        }
        return _query_data(self._get("query_range", params, timeout_seconds))
