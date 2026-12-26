"""复用请求中间件的 JSON 记录，按应用独立导出业务日志。"""

import asyncio
import json
import logging
import os
import sys
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from time import time_ns

from fastapi import FastAPI
from opentelemetry.context import Context
from opentelemetry.exporter.otlp.proto.http.log_exporter import OTLPLogExporter
from opentelemetry.logs import SeverityNumber
from opentelemetry.sdk.logs import LoggerProvider
from opentelemetry.sdk.logs.export import BatchLogRecordProcessor, LogRecordExporter
from opentelemetry.sdk.resources import Resource
from opentelemetry.trace import NonRecordingSpan, Span, set_span_in_context

logger = logging.getLogger("lab.requests")
logger.setLevel(logging.INFO)
if not logger.handlers:
    logger.addHandler(logging.StreamHandler(sys.stdout))


def create_exporter() -> LogRecordExporter:
    """由 SDK 读取 OTEL_EXPORTER_OTLP_LOGS_ENDPOINT，限制后台请求等待时间。"""
    return OTLPLogExporter(timeout=2)


@asynccontextmanager
async def open_logs(app: FastAPI) -> AsyncIterator[None]:
    """按应用创建有界批处理队列，关闭时先刷新再释放导出器。"""
    if os.getenv("LAB_LOGS_ENABLED", "").strip().lower() not in {"true", "1"}:
        yield
        return

    provider = LoggerProvider(
        resource=Resource({"service.name": app.title}), shutdown_on_exit=False
    )
    try:
        processor = BatchLogRecordProcessor(
            create_exporter(),
            max_queue_size=2048,
            max_export_batch_size=256,
            schedule_delay_millis=1000,
        )
        provider.add_log_record_processor(processor)
        app.state.logger_provider = provider
        yield
    finally:
        app.state.logger_provider = None
        try:
            await asyncio.to_thread(provider.force_flush)
        finally:
            await asyncio.to_thread(provider.shutdown)


def write_request(app: FastAPI, record: dict[str, object], span: Span) -> None:
    """所有请求输出到 stdout，仅将已匹配业务路由的同一条 JSON 送入后台队列。"""
    body = json.dumps(record, ensure_ascii=False)
    logger.info(body)
    provider: LoggerProvider | None = app.state.logger_provider
    if provider is None or "route" not in record:
        return

    # 只调整导出级别，保持容器的访问日志格式和输出方式不变。
    status = record["status_code"]
    severity = SeverityNumber.INFO
    if isinstance(status, int) and status >= 400:
        severity = SeverityNumber.ERROR if status >= 500 else SeverityNumber.WARN

    # SERVER Span 已结束。显式绑定本跳标识，追踪关闭时也要隔离外层调用的上下文。
    context = set_span_in_context(NonRecordingSpan(span.get_span_context()), Context())
    provider.get_logger("lab.requests").emit(
        timestamp=time_ns(),
        context=context,
        severity_number=severity,
        severity_text=severity.name,
        body=body,
    )
