"""按 TraceQL 搜索调用链，或按 Trace ID 获取有界的调用树。"""

from collections.abc import Callable
from datetime import datetime, timedelta
from typing import Any, Self

from pydantic import BaseModel, Field, JsonValue, field_validator, model_validator

from microsre.tools.base import Tool, ToolArgumentError, resolve_tool_timeout
from microsre.tools.common.results import MAX_RESULT_BYTES, bounded_result, json_size
from microsre.tools.common.time import (
    UTCTime,
    format_time,
    resolve_window,
    utc_now,
    validate_window,
)
from microsre.tools.tempo.client import TempoClient
from microsre.tools.tempo.parser import parse_trace, search_summary, validate_trace_id


class SearchTracesParams(BaseModel, extra="forbid", strict=True):
    """判重时保留相对窗口，实际执行时才确定查询边界。"""

    query: str = Field(min_length=1, max_length=4096, description="TraceQL 调用链搜索表达式")
    start: UTCTime | None = Field(None, description="带时区的 RFC3339 起点，与 end 成对提供")
    end: UTCTime | None = Field(None, description="带时区的 RFC3339 终点，与 start 成对提供")
    window_minutes: int | None = Field(None, ge=1, le=60, description="回溯分钟数，默认 5")
    limit: int = Field(10, ge=1, le=50, description="最多返回的调用链摘要数")

    @field_validator("query")
    @classmethod
    def non_blank(cls, value: str) -> str:
        """仅校验非空，表达式由 Tempo 解析。"""
        if not value.strip():
            raise ToolArgumentError(hint="query 必须包含非空 TraceQL 表达式。")
        return value

    @model_validator(mode="after")
    def validate_range(self) -> Self:
        """检查成对时间和相对窗口，未指定时间时补齐默认值。"""
        if validate_window(self.start, self.end, self.window_minutes) is None:
            self.window_minutes = 5
        return self


class GetTraceParams(BaseModel, extra="forbid", strict=True):
    """规范化标识，使不同大小写的请求使用同一判重键。"""

    trace_id: str = Field(description="非全零的 32 位十六进制 Trace ID")

    @field_validator("trace_id")
    @classmethod
    def normalize(cls, value: str) -> str:
        """禁止通过 ID 插入额外路径或参数。"""
        return validate_trace_id(value)


class SearchTraces(Tool):
    """搜索候选 Trace，保留服务端命中顺序。"""

    name = "search_traces"
    description = (
        "用 TraceQL 搜索 Tempo 调用链摘要和匹配 Span 示例，默认最近 5 分钟。"
        "可用 window_minutes 或成对的 start、end 指定最多 60 分钟。"
        "结果不保证全局排序，不能用作完整统计。truncated=true 表示本地截断。"
        "选取 trace_id 后用 get_trace 核对调用关系。"
    )
    parameters: type[BaseModel] = SearchTracesParams
    supports_concurrency = True
    provides_evidence = True

    def __init__(self, client: TempoClient, *, clock: Callable[[], datetime] = utc_now) -> None:
        """注入命令级客户端和 UTC 时钟。"""
        self._client = client
        self._clock = clock

    def execute(self, arguments: dict[str, Any]) -> JsonValue:
        """直接调用时同样校验时间范围和参数类型。"""
        params = SearchTracesParams.model_validate(arguments)
        return self.execute_with_timeout(
            params.model_dump(), timeout_seconds=resolve_tool_timeout(self)
        )

    def execute_with_timeout(
        self, arguments: dict[str, Any], *, timeout_seconds: float
    ) -> JsonValue:
        """按秒对齐时间并多请求一条摘要，区分恰好满页和数量截断。"""
        start, end = resolve_window(arguments, self._clock)
        first = datetime.fromisoformat(start).replace(microsecond=0)
        end_time = datetime.fromisoformat(end)
        last = end_time.replace(microsecond=0)
        # 绝对窗口尽量覆盖最后一个不足整秒的区间，仍不超过一小时。
        # 相对窗口两端同时向下对齐，保持指定的分钟数。
        if arguments["end"] and end_time.microsecond and last - first < timedelta(hours=1):
            last += timedelta(seconds=1)
        limit = arguments["limit"]
        rows = self._client.search(
            query=arguments["query"],
            start=int(first.timestamp()),
            end=int(last.timestamp()),
            limit=limit + 1,
            timeout_seconds=timeout_seconds,
        )
        data = [search_summary(row) for row in rows[: limit + 1]]
        return bounded_result(
            "tempo", "traces", {"start": format_time(first), "end": format_time(last)}, data, limit
        )


def _bounded_trace(trace_id: str, batches: list[dict[str, Any]] | None) -> dict[str, JsonValue]:
    """先为根、错误及其祖先保留空间，再按原遍历顺序输出完整记录。"""
    spans, partial = parse_trace(batches, trace_id) if batches is not None else ([], False)
    result: dict[str, JsonValue] = {
        "source": "tempo",
        "result_type": "trace",
        "trace_id": trace_id,
        "found": batches is not None,
        "partial": partial,
        "total_spans": len(spans),
        "count": len(spans),
        "data": [],
        "truncated": False,
    }
    if batches is None:
        result["hint"] = "未找到调用链，可能存在异步导出延迟，请稍后核对。"
        return result

    # 逆序传播优先级，避免为每条错误重复回溯整段深链。
    important: set[str | None] = set()
    for span in reversed(spans):
        if (
            span["status"] == "ERROR"
            or "error.type" in span["attributes"]
            or span["span_id"] in important
        ):
            important.update((span["span_id"], span["parent_span_id"]))

    remaining = MAX_RESULT_BYTES - json_size(result)
    selected: set[str] = set()
    for span in sorted(spans, key=lambda s: (s["span_id"] not in important, s["depth"] > 0)):
        if span["depth"] and span["parent_span_id"] not in selected:
            continue
        size = json_size(span) + bool(selected)
        if size <= remaining:
            selected.add(span["span_id"])
            remaining -= size
    result.update(
        data=[s for s in spans if s["span_id"] in selected],
        count=len(selected),
        truncated=len(selected) < len(spans),
    )
    return result


class GetTrace(Tool):
    """按标识获取一次调用的父子关系、时长和错误信息。"""

    name = "get_trace"
    description = (
        "按 trace_id 获取 Tempo 调用树，data 为父节点在前的 Span 列表。"
        "duration_ms 包含子调用等待时间。found=false 可能是异步导出延迟，"
        "partial=true 表示已知断链或多根，truncated=true 表示本地截断。"
    )
    parameters: type[BaseModel] = GetTraceParams
    supports_concurrency = True
    provides_evidence = True

    def __init__(self, client: TempoClient) -> None:
        """复用命令内的 Tempo 客户端。"""
        self._client = client

    def execute(self, arguments: dict[str, Any]) -> JsonValue:
        """直接调用时同样校验标识和工具超时。"""
        params = GetTraceParams.model_validate(arguments)
        return self.execute_with_timeout(
            params.model_dump(), timeout_seconds=resolve_tool_timeout(self)
        )

    def execute_with_timeout(
        self, arguments: dict[str, Any], *, timeout_seconds: float
    ) -> JsonValue:
        """区分未找到、上游缺失与本地结果裁剪。"""
        trace_id = arguments["trace_id"]
        batches = self._client.get_trace(trace_id, timeout_seconds=timeout_seconds)
        return _bounded_trace(trace_id, batches)
