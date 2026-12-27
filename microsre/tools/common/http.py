"""为只读数据源复用同步连接池和有界的 HTTP 响应读取。"""

from types import TracebackType
from typing import Self

import httpx

_MAX_RESPONSE_BYTES = 1024 * 1024


class ReadOnlyClient:
    """只负责传输，路径、查询参数和 API 错误由各数据源定义。"""

    response_error: type[RuntimeError] = RuntimeError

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

    def _request(
        self, path: str, params: dict[str, str], timeout_seconds: float
    ) -> tuple[int, bytes]:
        """按实际字节数限制响应大小，返回状态码和正文供调用方识别协议错误。"""
        try:
            with self._http.stream("GET", path, params=params, timeout=timeout_seconds) as response:
                if response.status_code in (408, 504):
                    raise TimeoutError
                if response.is_redirect:
                    return response.status_code, b""
                # 读取前拒绝压缩，避免先解压再检查大小。
                if response.headers.get("content-encoding", "identity").lower() != "identity":
                    raise self.response_error
                body = bytearray()
                for chunk in response.iter_bytes():
                    if len(body) + len(chunk) > _MAX_RESPONSE_BYTES:
                        raise self.response_error
                    body.extend(chunk)
                return response.status_code, bytes(body)
        except httpx.TimeoutException:
            raise TimeoutError from None
        except (httpx.DecodingError, httpx.RemoteProtocolError):
            raise self.response_error from None
        except httpx.RequestError:
            raise ConnectionError from None
