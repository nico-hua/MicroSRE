"""复用服务生命周期、请求日志和两跳 HTTP 调用的错误处理。"""

import json
import logging
import os
import re
import sys
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from time import perf_counter
from uuid import uuid4

import httpx
from fastapi import FastAPI, HTTPException, Request, Response
from pydantic import AnyHttpUrl, ValidationError
from starlette.middleware.base import RequestResponseEndpoint

from lab.services.models import CheckoutRequest, Health, PaymentRequest, PaymentResult

logger = logging.getLogger("lab.requests")
logger.setLevel(logging.INFO)
if not logger.handlers:
    logger.addHandler(logging.StreamHandler(sys.stdout))


def _base_url(service: str) -> str:
    """在启动时校验下游基础地址，配置错误仅报告变量名。"""
    key = f"{service.upper()}_URL"
    try:
        url = AnyHttpUrl(os.getenv(key, f"http://{service}:8000"))
        if url.username or url.password or url.query is not None or url.fragment is not None:
            raise ValueError
    except ValueError:
        raise ValueError(f"{key} 必须是无凭据、查询串和片段的 HTTP(S) 基础地址") from None
    return str(url)


def create_service(
    name: str, *, downstream: str | None = None, timeout_seconds: float = 3.0
) -> FastAPI:
    """为每个服务安装相同的请求标识、访问日志和本地健康检查。"""

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        """有下游的进程在启动时创建连接池，在退出时统一关闭。"""
        if downstream is None:
            yield
            return
        async with httpx.AsyncClient(
            base_url=_base_url(downstream),
            timeout=httpx.Timeout(timeout_seconds, connect=1.0),
            trust_env=False,
        ) as client:
            app.state.client = client
            yield

    app = FastAPI(title=name, lifespan=lifespan)
    app.state.downstream = downstream

    @app.middleware("http")
    async def log_request(request: Request, call_next: RequestResponseEndpoint) -> Response:
        """转发安全的请求标识，记录响应状态和本跳耗时，省略查询串和请求正文。"""
        started = perf_counter()
        request_id = request.headers.get("X-Request-ID", "")
        if not re.fullmatch(r"[A-Za-z0-9._:-]{1,128}", request_id):
            request_id = str(uuid4())
        request.state.request_id = request_id
        request.state.diagnostics = {}
        status = 500
        try:
            response = await call_next(request)
            status = response.status_code
            response.headers["X-Request-ID"] = request_id
            return response
        finally:
            record = {
                "timestamp": datetime.now(UTC).isoformat(),
                "service": name,
                "request_id": request_id,
                "method": request.method,
                "path": request.url.path,
                "status_code": status,
                "duration_ms": round((perf_counter() - started) * 1000, 3),
                **request.state.diagnostics,
            }
            logger.info(json.dumps(record, ensure_ascii=False))

    @app.get("/health")
    async def health() -> Health:
        """独立检查进程存活，避免下游故障让所有服务都失去健康状态。"""
        return Health(service=name)

    return app


async def post_downstream(request: Request, path: str, payload: CheckoutRequest) -> PaymentResult:
    """向下一跳发送一次请求，拒绝与当前交易不符的响应，不回显下游原文。"""
    client: httpx.AsyncClient = request.app.state.client
    downstream: str = request.app.state.downstream
    diagnostics = request.state.diagnostics
    diagnostics["downstream"] = downstream

    def failure(status: int, code: str) -> HTTPException:
        """日志和响应共用错误分类，保留发生错误的直接下游名称。"""
        diagnostics["error_code"] = code
        return HTTPException(status, detail={"service": downstream, "code": code})

    try:
        response = await client.post(
            path,
            json=payload.model_dump(mode="json"),
            headers={"X-Request-ID": request.state.request_id},
        )
    except httpx.TimeoutException:
        raise failure(504, "downstream_timeout") from None
    except httpx.NetworkError:
        raise failure(503, "downstream_unavailable") from None
    except httpx.RequestError:
        raise failure(502, "downstream_error") from None

    diagnostics["downstream_status"] = response.status_code
    if response.status_code == 504:
        raise failure(504, "downstream_timeout")
    if not response.is_success:
        raise failure(502, "downstream_error")

    try:
        result = PaymentResult.model_validate_json(response.content)
    except ValidationError:
        raise failure(502, "invalid_response") from None
    if (
        result.amount_cents != payload.amount_cents
        or result.currency != payload.currency
        or (isinstance(payload, PaymentRequest) and result.order_id != payload.order_id)
    ):
        raise failure(502, "invalid_response")
    return result
