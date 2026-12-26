"""限定只读端点、响应大小和错误边界的同步 Prometheus 客户端。"""

import json
import re
from types import TracebackType
from typing import Self

import httpx

_MAX_RESPONSE_BYTES = 1024 * 1024


class PrometheusHTTPError(RuntimeError):
    """HTTP 层返回非成功状态，包含拒绝跟随的重定向。"""


class PrometheusAPIError(RuntimeError):
    """Prometheus 在响应中明确报告请求失败。"""


class PrometheusResponseError(RuntimeError):
    """响应超限或不符合指标名称列表协议。"""


def _metric_names(response: httpx.Response) -> list[str]:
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
        if payload.get("errorType") == "timeout":
            raise TimeoutError
        raise PrometheusAPIError
    if not response.is_success:
        raise PrometheusHTTPError
    if not isinstance(payload, dict) or payload.get("status") != "success":
        raise PrometheusResponseError
    names = payload.get("data")
    if not isinstance(names, list) or any(
        not isinstance(name, str) or not name.strip() or not name.isprintable() for name in names
    ):
        raise PrometheusResponseError
    return names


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

    def list_metrics(self, *, prefix: str, limit: int, timeout_seconds: float) -> list[str]:
        """仅查询指标名称，保留部署在反向代理路径下的基础地址。"""
        params = {"limit": str(limit)}
        if prefix:
            # 先转义正则元字符，再转义 PromQL 字符串中的引号与反斜杠。
            pattern = json.dumps("^" + re.escape(prefix) + ".*", ensure_ascii=False)
            params["match[]"] = "{__name__=~" + pattern + "}"
        try:
            with self._http.stream(
                "GET", "api/v1/label/__name__/values", params=params, timeout=timeout_seconds
            ) as response:
                return _metric_names(response)
        except httpx.TimeoutException:
            raise TimeoutError from None
        except (httpx.DecodingError, httpx.RemoteProtocolError):
            raise PrometheusResponseError from None
        except httpx.RequestError:
            raise ConnectionError from None
