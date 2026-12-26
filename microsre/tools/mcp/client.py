"""在同步命令中复用官方 MCP SDK 的异步 Streamable HTTP 会话。"""

import logging
from collections.abc import AsyncIterator, Callable, Iterator
from contextlib import ExitStack, asynccontextmanager, contextmanager
from datetime import timedelta
from typing import Any

import httpx
from anyio import CancelScope, Event, fail_after
from anyio.abc import TaskStatus
from anyio.from_thread import BlockingPortal, start_blocking_portal
from mcp import ClientSession, types
from mcp.client.streamable_http import streamable_http_client
from mcp.shared.exceptions import McpError

from microsre.tools.base import DEFAULT_TOOL_TIMEOUT_SECONDS, ToolArgumentError

logger = logging.getLogger(__name__)


def _is_timeout(error: BaseException) -> bool:
    """从 SDK 的任务组异常中识别底层读写和 HTTP 网关超时。"""
    if isinstance(error, BaseExceptionGroup):
        return any(_is_timeout(item) for item in error.exceptions)
    if isinstance(error, httpx.HTTPStatusError):
        return error.response.status_code in (408, 504)
    return isinstance(error, (TimeoutError, httpx.TimeoutException))


@asynccontextmanager
async def _open_session(url: str) -> AsyncIterator[tuple[ClientSession, httpx.AsyncClient]]:
    """在同一任务中建立并依次关闭 SDK 会话、传输和 HTTP 连接池。"""
    timeout = DEFAULT_TOOL_TIMEOUT_SECONDS
    async with (
        httpx.AsyncClient(timeout=timeout, follow_redirects=False, trust_env=False) as http,
        streamable_http_client(url, http_client=http) as (reader, writer, _),
        ClientSession(reader, writer, read_timeout_seconds=timedelta(seconds=timeout)) as session,
    ):
        with fail_after(timeout):
            await session.initialize()
        yield session, http


class MCPClient:
    """向同步加载器和工具提供单个已初始化会话，生命周期由命令管理。"""

    def __init__(
        self, portal: BlockingPortal, session: ClientSession, http: httpx.AsyncClient
    ) -> None:
        """绑定当前命令的事件循环及所在服务的会话。"""
        self._portal = portal
        self._session = session
        self._http = http
        self._stop = Event()
        self._active: CancelScope | None = None
        self._failure: type[ConnectionError | TimeoutError] | None = None

    @classmethod
    async def hold_session(
        cls, portal: BlockingPortal, url: str, *, task_status: TaskStatus["MCPClient"]
    ) -> None:
        """初始化失败直接上报，已建立会话的传输故障只通知当前请求。"""
        client = None
        try:
            async with _open_session(url) as (session, http):
                client = cls(portal, session, http)
                task_status.started(client)
                await client._stop.wait()
        except Exception as error:
            if client is None:
                raise
            # SDK 的 HTTP 任务可能先于响应结束，异步任务组的异常会在退出时才传出。
            # 唤醒同一循环中仍在等待的请求，避免断连被误判为超时或覆盖调查结果。
            client._failure = TimeoutError if _is_timeout(error) else ConnectionError
            if client._active is not None:
                client._active.cancel()
            else:
                logger.warning("MCP 会话意外关闭。")

    @contextmanager
    def _request(self, timeout: float) -> Iterator[None]:
        """串行会话至多有一个等待中的请求，断开后拒绝继续写入。"""
        if self._failure is not None:
            raise ConnectionError("MCP 会话已断开")
        # 每个服务独占一个串行 HTTP 客户端。恢复默认值，避免影响后续调用和会话关闭。
        previous = self._http.timeout
        with fail_after(timeout) as scope:
            self._active = scope
            try:
                self._http.timeout = httpx.Timeout(timeout)
                yield
            finally:
                self._http.timeout = previous
                self._active = None
        if self._failure is not None:
            raise self._failure("MCP 通信失败")

    def list_tools(self) -> list[types.Tool]:
        """一次获取服务的完整工具清单。"""
        return self._portal.call(self._discover)

    async def _discover(self) -> list[types.Tool]:
        """按游标逐页发现，限制总等待时间并拒绝游标循环。"""
        tools: list[types.Tool] = []
        seen: set[str] = set()
        params = None
        with self._request(DEFAULT_TOOL_TIMEOUT_SECONDS):
            while True:
                page = await self._session.list_tools(params=params)
                tools.extend(page.tools)
                cursor = page.nextCursor
                if cursor is None:
                    return tools
                if cursor in seen:
                    raise ValueError("MCP 工具列表分页游标重复")
                seen.add(cursor)
                params = types.PaginatedRequestParams(cursor=cursor)

    def call_tool(
        self, name: str, arguments: dict[str, Any], *, timeout_seconds: float
    ) -> types.CallToolResult:
        """以原始名称调用远端，区分超时、远端参数错误和一般通信错误。"""
        try:
            return self._portal.call(self._call, name, arguments, timeout_seconds)
        except httpx.TimeoutException:
            raise TimeoutError from None
        except McpError as error:
            if error.error.code in (408, 504):
                raise TimeoutError from None
            if error.error.code == types.INVALID_PARAMS:
                raise ToolArgumentError from None
            raise RuntimeError("MCP 请求失败") from None

    async def _call(
        self, name: str, arguments: dict[str, Any], timeout: float
    ) -> types.CallToolResult:
        """限定整个调用及 SDK 读响应时间，不自动加载服务声明的输出 Schema 引用。"""
        # 直接使用 SDK 的类型化请求，避免 call_tool 额外刷新清单或解析不可信 outputSchema。
        params = types.CallToolRequestParams(name=name, arguments=arguments)
        with self._request(timeout):
            return await self._session.send_request(
                types.ClientRequest(types.CallToolRequest(params=params)),
                types.CallToolResult,
                request_read_timeout_seconds=timedelta(seconds=timeout),
            )


@contextmanager
def mcp_connections() -> Iterator[Callable[[str], MCPClient]]:
    """每条命令共享一个事件循环，各服务分别在自己的任务中进入和退出上下文。"""
    with start_blocking_portal() as portal, ExitStack() as sessions:

        def connect(url: str) -> MCPClient:
            """进入成功即登记清理操作，后续任一服务初始化失败也会逐一释放。"""
            # 同一任务等待关闭信号，避免把模型异常或用户中断传进 SDK 任务组。
            task, client = portal.start_task(MCPClient.hold_session, portal, url)
            sessions.callback(task.result)
            sessions.callback(portal.call, client._stop.set)
            return client

        yield connect
