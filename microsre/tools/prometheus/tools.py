"""将指标发现、PromQL 查询和有界结果适配到统一工具接口。"""

from collections.abc import Callable
from datetime import datetime
from typing import Any, Self

from pydantic import BaseModel, Field, JsonValue, field_validator, model_validator

from microsre.tools.base import Tool, ToolArgumentError, resolve_tool_timeout
from microsre.tools.common.results import MAX_POINTS, MAX_RESULT_BYTES, bounded_result, json_size
from microsre.tools.common.sanitize import clean_text, redact
from microsre.tools.common.time import (
    UTCTime,
    format_time,
    resolve_window,
    utc_now,
    validate_window,
)
from microsre.tools.prometheus.client import PrometheusClient


class ListMetricsParams(BaseModel, extra="forbid", strict=True):
    """前缀是普通文本，不接受 PromQL 表达式或连接参数。"""

    prefix: str = Field(default="", max_length=256, description="指标名的字面前缀，空串表示全部")
    limit: int = Field(default=50, ge=1, le=100, description="最多返回的指标名称数量")

    @field_validator("prefix")
    @classmethod
    def printable_prefix(cls, value: str) -> str:
        """拒绝控制字符，避免生成非法的匹配表达式。"""
        if not value.isprintable():
            raise ValueError("前缀不能包含控制字符")
        return value


class ListMetrics(Tool):
    """共享线程安全的 HTTPX 客户端，每次调用独立构造参数和结果。"""

    name = "list_metrics"
    description = (
        "发现 Prometheus 中可用的指标名称。构建 PromQL 前先按前缀查找指标，"
        "不查询指标值。truncated 为 true 时可缩小前缀范围。"
    )
    parameters: type[BaseModel] = ListMetricsParams
    supports_concurrency = True
    provides_evidence = True

    def __init__(self, client: PrometheusClient) -> None:
        """使用加载器管理的只读数据源。"""
        self._client = client

    def execute(self, arguments: dict[str, Any]) -> JsonValue:
        """直接调用时也补齐参数默认值，注册器会直接走超时感知入口。"""
        params = ListMetricsParams.model_validate(arguments)
        return self.execute_with_timeout(
            params.model_dump(), timeout_seconds=resolve_tool_timeout(self)
        )

    def execute_with_timeout(
        self, arguments: dict[str, Any], *, timeout_seconds: float
    ) -> JsonValue:
        """多取一项区分恰好满页与截断，只向模型返回完整名称。"""
        limit = arguments["limit"]
        names = self._client.list_metrics(
            prefix=arguments["prefix"], limit=limit + 1, timeout_seconds=timeout_seconds
        )
        metrics: list[JsonValue] = []
        result: dict[str, JsonValue] = {
            "source": "prometheus",
            "metrics": metrics,
            "count": limit,
            "truncated": False,
        }
        # 用最大可能的 count 和较长的 false 预留 JSON 外壳，逐项计入引号和分隔符。
        remaining = MAX_RESULT_BYTES - json_size(result)
        for original in names[:limit]:
            name = clean_text(original)
            size = json_size(name) + bool(metrics)
            if size > remaining:
                break
            metrics.append(name)
            remaining -= size
        result["count"] = len(metrics)
        result["truncated"] = len(names) > len(metrics)
        return result


class QueryPrometheusParams(BaseModel, extra="forbid", strict=True):
    """在注册器判重前归一化时区和步长，保留相对窗口到执行时再求值。"""

    query: str = Field(min_length=1, max_length=4096, description="只读 PromQL 表达式")
    time: UTCTime | None = Field(None, description="带时区的 RFC3339 即时查询时间")
    start: UTCTime | None = Field(None, description="带时区的 RFC3339 范围起点，须同时提供 end")
    end: UTCTime | None = Field(None, description="带时区的 RFC3339 范围终点，须同时提供 start")
    window_minutes: int | None = Field(None, ge=1, le=60, description="从执行时刻回溯的分钟数")
    step_seconds: int | None = Field(None, ge=5, description="仅用于范围查询，默认每 15 秒求值")
    limit: int = Field(10, ge=1, le=50, description="最多返回的时间序列数")

    @field_validator("query")
    @classmethod
    def non_blank_query(cls, query: str) -> str:
        """保留表达式内部的空格、换行和引号。"""
        if not query.strip():
            raise ToolArgumentError(hint="query 必须包含非空 PromQL 表达式。")
        return query

    @model_validator(mode="after")
    def validate_range(self) -> Self:
        """范围最多一小时，首个计算点在起点，终点落在步长上时也包含在内。"""
        span = validate_window(self.start, self.end, self.window_minutes)
        if self.time is not None and span is not None:
            raise ToolArgumentError(hint="time、start/end 和 window_minutes 只能选一组。")
        if span is None:
            if self.step_seconds is not None:
                raise ToolArgumentError(hint="即时查询不能设置 step_seconds。")
            return self
        if self.step_seconds is None:
            self.step_seconds = 15
        if span.seconds // self.step_seconds + 1 > MAX_POINTS:
            raise ToolArgumentError(
                hint="每条序列最多 300 个计算点，请增大步长 step_seconds 或缩短时间窗口。"
            )
        return self


class QueryPrometheus(Tool):
    """按请求独立计算时间和传输参数，复用指标发现使用的线程安全客户端。"""

    name = "query_prometheus"
    description = (
        "只读执行 PromQL。默认查询当前时刻，或用 time 指定时刻。范围查询用 start 和 end"
        " 或 window_minutes，三种方式互斥。绝对时间用带时区的 RFC3339，结果统一为 UTC。"
        "范围最多 60 分钟、300 个计算点。按 result_type 读取标签和 [Unix 秒, 字符串值]。"
        "truncated=true 表示数据不完整，需缩小范围或增大步长。空结果不代表正常。"
    )
    parameters: type[BaseModel] = QueryPrometheusParams
    supports_concurrency = True
    provides_evidence = True

    def __init__(
        self, client: PrometheusClient, *, clock: Callable[[], datetime] = utc_now
    ) -> None:
        """注入命令级客户端和返回带时区时间的时钟。"""
        self._client = client
        self._clock = clock

    def execute(self, arguments: dict[str, Any]) -> JsonValue:
        """直接调用也按注册器的参数约束和默认超时执行。"""
        params = QueryPrometheusParams.model_validate(arguments)
        return self.execute_with_timeout(
            params.model_dump(), timeout_seconds=resolve_tool_timeout(self)
        )

    def execute_with_timeout(
        self, arguments: dict[str, Any], *, timeout_seconds: float
    ) -> JsonValue:
        """排队后再读取时钟，多取一条序列来区分满页与截断。"""
        query, limit = arguments["query"], arguments["limit"]
        step = arguments["step_seconds"]
        timing: dict[str, JsonValue]
        if step is None:
            instant = format_time(arguments["time"] or self._clock())
            timing = {"time": instant}
            response = self._client.query(
                query=query, time=instant, limit=limit + 1, timeout_seconds=timeout_seconds
            )
        else:
            first, last = resolve_window(arguments, self._clock)
            timing = {"start": first, "end": last, "step_seconds": step}
            response = self._client.query_range(
                query=query,
                start=first,
                end=last,
                step_seconds=step,
                limit=limit + 1,
                timeout_seconds=timeout_seconds,
            )
        # 在计算结果字节数之前清理外部标签和文本，避免敏感值进入历史和证据。
        kind, data = response["resultType"], response["result"]
        if kind in ("vector", "matrix"):
            data = [row | {"metric": redact(row["metric"])} for row in data[: limit + 1]]
        elif kind == "string":
            data = [data[0], clean_text(data[1])]
        return bounded_result("prometheus", kind, timing, data, limit)
