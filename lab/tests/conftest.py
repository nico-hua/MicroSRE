"""为每个离线实验提供独立的服务依赖。"""

from collections.abc import AsyncIterator
from contextlib import AsyncExitStack
from functools import partial

import httpx
import pytest
import pytest_asyncio

from lab.tests.fakes import URLS, Lab


@pytest.fixture(autouse=True)
def tracing_disabled(monkeypatch: pytest.MonkeyPatch) -> None:
    """不继承宿主机的追踪开关，专项测试显式启用内存导出。"""
    monkeypatch.setenv("LAB_TRACING_ENABLED", "false")


@pytest.fixture(autouse=True)
def logs_disabled(monkeypatch: pytest.MonkeyPatch) -> None:
    """默认只写本地日志，禁止宿主机环境意外启用 OTLP 日志请求。"""
    monkeypatch.setenv("LAB_LOGS_ENABLED", "false")


@pytest_asyncio.fixture
async def lab(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[Lab]:
    """使用各服务自己的生命周期和 HTTP 客户端，仅替换网络传输层。"""
    instance = Lab()
    monkeypatch.setenv("ORDER_URL", URLS["order"])
    monkeypatch.setenv("PAYMENT_URL", URLS["payment"])
    # 构造时注入传输，保留各服务的地址和超时，也避免反复创建真实 TLS 连接池。
    monkeypatch.setattr(
        httpx, "AsyncClient", partial(httpx.AsyncClient, transport=instance.transport)
    )
    async with instance.client, AsyncExitStack() as stack:
        for app in reversed(instance.apps.values()):
            await stack.enter_async_context(app.router.lifespan_context(app))
        yield instance
