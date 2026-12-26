"""复用服务生命周期、请求日志和两跳 HTTP 调用的错误处理。"""

import os
import re
from collections.abc import AsyncIterator, Callable
from contextlib import AbstractAsyncContextManager, AsyncExitStack, asynccontextmanager
from datetime import UTC, datetime
from time import perf_counter
from typing import Annotated
from uuid import UUID, uuid4

import httpx
from fastapi import Depends, FastAPI, Header, HTTPException, Request, Response
from fastapi.responses import JSONResponse
from opentelemetry.trace import INVALID_SPAN, Span
from pydantic import AnyHttpUrl, ValidationError
from starlette.middleware.base import RequestResponseEndpoint

from lab.services import logs, tracing
from lab.services.metrics import ServiceMetrics
from lab.services.models import (
    CheckoutRequest,
    DependencyError,
    Health,
    OrderRecord,
    OrderStore,
    PaymentRequest,
    PaymentResult,
    ReceiptStore,
)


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
    name: str,
    *,
    downstream: str | None = None,
    timeout_seconds: float = 3.0,
    storage_factory: Callable[[], AbstractAsyncContextManager[OrderStore | ReceiptStore]]
    | None = None,
) -> FastAPI:
    """为每个服务安装请求标识、访问日志、业务指标和本地健康检查。"""

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        """按服务所需创建连接池，部分启动失败时也按逆序清理。"""
        async with AsyncExitStack() as stack:
            if downstream is not None:
                app.state.client = await stack.enter_async_context(
                    httpx.AsyncClient(
                        base_url=_base_url(downstream),
                        timeout=httpx.Timeout(timeout_seconds, connect=1.0),
                        trust_env=False,
                    )
                )
            if storage_factory is not None:
                app.state.store = await stack.enter_async_context(storage_factory())
            await stack.enter_async_context(tracing.open_tracing(app))
            await stack.enter_async_context(logs.open_logs(app))
            yield

    app = FastAPI(title=name, lifespan=lifespan)
    app.state.downstream = downstream
    app.state.tracer_provider = None
    app.state.logger_provider = None
    metrics = ServiceMetrics(name)
    app.add_api_route("/metrics", metrics.scrape, methods=["GET"], include_in_schema=False)

    @app.exception_handler(DependencyError)
    async def dependency_error(request: Request, exc: DependencyError) -> JSONResponse:
        """仅暴露失效的依赖与错误类别，驱动异常正文不进入响应或日志。"""
        code = exc.code
        metrics.dependency_error(exc.dependency, code)
        request.state.diagnostics.update(dependency=exc.dependency, error_code=code)
        return JSONResponse(
            status_code=504 if exc.timeout else 503,
            content={"detail": {"service": exc.dependency, "code": code}},
        )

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
        route = metrics.begin_request(request)
        span: Span = INVALID_SPAN
        try:
            with tracing.server_span(request, route) as span:
                try:
                    response = await call_next(request)
                    status = response.status_code
                finally:
                    tracing.http_status(span, status, request.state.diagnostics.get("error_code"))
            response.headers["X-Request-ID"] = request_id
            # 支付结果未知时也可按订单号查询，调用方无需记录幂等键到日志。
            if "order_id" in request.state.diagnostics:
                response.headers["X-Order-ID"] = request.state.diagnostics["order_id"]
            return response
        finally:
            elapsed = perf_counter() - started
            if route is not None:
                metrics.finish_request(request.method, route, status, elapsed)
                request.state.diagnostics["route"] = route
            record = {
                "timestamp": datetime.now(UTC).isoformat(),
                "service": name,
                "request_id": request_id,
                "method": request.method,
                "path": request.url.path,
                "status_code": status,
                "duration_ms": round(elapsed * 1000, 3),
                **request.state.diagnostics,
            }
            logs.write_request(app, record, span)

    @app.get("/health")
    async def health() -> Health:
        """独立检查进程存活，避免下游故障让所有服务都失去健康状态。"""
        return Health(service=name)

    return app


def failure(request: Request, status: int, code: str, service: str) -> HTTPException:
    """日志和响应共用错误分类，不回显下游原文。"""
    request.state.diagnostics["error_code"] = code
    return HTTPException(status, detail={"service": service, "code": code})


async def read_key(
    request: Request, idempotency_key: str | None = Header(default=None)
) -> str | None:
    """拒绝重复头、空白和过长的幂等键，避免不同服务对同一请求解析不一致。"""
    if idempotency_key is not None and (
        len(request.headers.getlist("Idempotency-Key")) != 1
        or not re.fullmatch(r"[!-~]{1,128}", idempotency_key)
    ):
        raise failure(request, 422, "invalid_idempotency_key", request.app.title)
    return idempotency_key


IdempotencyKey = Annotated[str | None, Depends(read_key)]


async def _request(
    request: Request, path: str, payload: CheckoutRequest | None = None, key: str | None = None
) -> httpx.Response:
    """仅转发约定的请求头，区分查询未命中、业务冲突和传输错误。"""
    client: httpx.AsyncClient = request.app.state.client
    downstream: str = request.app.state.downstream
    diagnostics = request.state.diagnostics
    diagnostics["downstream"] = downstream
    headers = {"X-Request-ID": request.state.request_id}
    if key is not None:
        headers["Idempotency-Key"] = key
    method, route = ("GET", "/orders/{order_id}") if payload is None else ("POST", path)
    with tracing.downstream_span(request, method, route, headers) as span:
        try:
            if payload is None:
                response = await client.get(path, headers=headers)
            else:
                response = await client.post(
                    path, json=payload.model_dump(mode="json"), headers=headers
                )
        except httpx.TimeoutException:
            raise failure(request, 504, "downstream_timeout", downstream) from None
        except httpx.NetworkError:
            raise failure(request, 503, "downstream_unavailable", downstream) from None
        except httpx.RequestError:
            raise failure(request, 502, "downstream_error", downstream) from None
        tracing.http_status(span, response.status_code)

    diagnostics["downstream_status"] = response.status_code
    if "order_id" not in diagnostics and "X-Order-ID" in response.headers:
        try:
            diagnostics["order_id"] = str(UUID(response.headers["X-Order-ID"]))
        except ValueError:
            raise failure(request, 502, "invalid_response", downstream) from None
    if response.status_code == 404 and payload is None:
        raise failure(request, 404, "order_not_found", downstream)
    if response.status_code == 409:
        # 区分换参重放与支付失败，只接受服务约定的错误码，不透传原始错误正文。
        try:
            error = response.json()
        except ValueError:
            error = None
        detail = error.get("detail") if isinstance(error, dict) else None
        code = detail.get("code") if isinstance(detail, dict) else None
        if code not in ("idempotency_conflict", "payment_conflict", "payment_failed"):
            code = "conflict"
        raise failure(request, 409, code, downstream)
    if response.status_code == 504:
        raise failure(request, 504, "downstream_timeout", downstream)
    if not response.is_success:
        raise failure(request, 502, "downstream_error", downstream)
    return response


async def post_downstream(
    request: Request, path: str, payload: CheckoutRequest, key: str | None = None
) -> PaymentResult:
    """确认支付回执属于当前交易，避免把格式错误或错单当成成功。"""
    response = await _request(request, path, payload, key)
    downstream = request.app.state.downstream

    try:
        result = PaymentResult.model_validate_json(response.content)
    except ValidationError:
        raise failure(request, 502, "invalid_response", downstream) from None
    if (
        result.amount_cents != payload.amount_cents
        or result.currency != payload.currency
        or (isinstance(payload, PaymentRequest) and result.order_id != payload.order_id)
    ):
        raise failure(request, 502, "invalid_response", downstream)
    request.state.diagnostics["order_id"] = str(result.order_id)
    return result


async def query_order(request: Request, order_id: UUID) -> OrderRecord:
    """查询下游订单，拒绝结构异常或订单号不匹配的结果。"""
    request.state.diagnostics["order_id"] = str(order_id)
    response = await _request(request, f"/orders/{order_id}")
    try:
        row = OrderRecord.model_validate_json(response.content)
    except ValidationError:
        raise failure(request, 502, "invalid_response", "order") from None
    if row.order_id != order_id:
        raise failure(request, 502, "invalid_response", "order")
    return row
