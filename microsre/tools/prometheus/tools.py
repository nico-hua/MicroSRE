"""将指标发现、PromQL 查询和有界结果适配到统一工具接口。"""

import json
import re
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Any, Self

from pydantic import BaseModel, Field, JsonValue, field_validator, model_validator

from microsre.tools.base import Tool, ToolArgumentError, resolve_tool_timeout
from microsre.tools.prometheus.client import PrometheusClient

_MAX_RESULT_BYTES = 16 * 1024
_RFC3339 = re.compile(
    r"[0-9]{4}-[0-9]{2}-[0-9]{2}[Tt][0-9]{2}:[0-9]{2}:[0-9]{2}(?:\.[0-9]+)?"
    r"(?:[Zz]|[+-](?:[01][0-9]|2[0-3]):[0-5][0-9])"
)


def _json_size(value: object) -> int:
    """按紧凑 JSON 的 UTF-8 字节数计入字符串转义和结构开销。"""
    return len(
        json.dumps(value, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode()
    )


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
        remaining = _MAX_RESULT_BYTES - _json_size(result)
        for name in names[:limit]:
            size = _json_size(name) + bool(metrics)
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
    time: datetime | None = Field(None, description="带时区的 RFC3339 即时查询时间")
    start: datetime | None = Field(None, description="带时区的 RFC3339 范围起点，须同时提供 end")
    end: datetime | None = Field(None, description="带时区的 RFC3339 范围终点，须同时提供 start")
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

    @field_validator("time", "start", "end", mode="before")
    @classmethod
    def utc_time(cls, value: object) -> datetime | None:
        """仅允许明确给出时区的 RFC3339 字符串，不使用本地时区推断。"""
        if value is None:
            return None
        if isinstance(value, str) and _RFC3339.fullmatch(value):
            try:
                return datetime.fromisoformat(value.upper()).astimezone(UTC)
            except (ValueError, OverflowError):
                pass
        raise ToolArgumentError(hint="time、start、end 请使用带时区的 RFC3339 时间。")

    @model_validator(mode="after")
    def validate_range(self) -> Self:
        """范围最多一小时，首个计算点在起点，终点落在步长上时也包含在内。"""
        if (self.start is None) != (self.end is None):
            raise ToolArgumentError(hint="start 和 end 必须成对提供。")
        if sum(v is not None for v in (self.time, self.start, self.window_minutes)) > 1:
            raise ToolArgumentError(hint="time、start/end 和 window_minutes 只能选一组。")
        if self.start is not None and self.end is not None:
            span = self.end - self.start
            if not timedelta(0) < span <= timedelta(hours=1):
                raise ToolArgumentError(hint="start 必须早于 end，查询跨度不能超过 60 分钟。")
        elif self.window_minutes is not None:
            span = timedelta(minutes=self.window_minutes)
        else:
            if self.step_seconds is not None:
                raise ToolArgumentError(hint="即时查询不能设置 step_seconds。")
            return self
        if self.step_seconds is None:
            self.step_seconds = 15
        if span.seconds // self.step_seconds + 1 > 300:
            raise ToolArgumentError(
                hint="每条序列最多 300 个计算点，请增大步长 step_seconds 或缩短时间窗口。"
            )
        return self


def _format_time(value: datetime) -> str:
    """请求和结果使用同一个 UTC 时间，方便按时间复查。"""
    return value.astimezone(UTC).isoformat().replace("+00:00", "Z")


def _now() -> datetime:
    """读取本次工具开始执行时的 UTC 时钟。"""
    return datetime.now(UTC)


def _query_result(
    response: dict[str, Any], timing: dict[str, JsonValue], limit: int
) -> dict[str, JsonValue]:
    """按实际返回类型保留原始样本对。超限只截取完整序列或矩阵的完整样本。"""
    kind, raw = response["resultType"], response["result"]
    data: list[JsonValue] = []
    result: dict[str, JsonValue] = {
        "source": "prometheus",
        "result_type": kind,
        **timing,
        "data": data,
        "count": limit,
        "truncated": False,
    }
    if kind in ("scalar", "string"):
        result.update(data=raw, count=1)
        if _json_size(result) > _MAX_RESULT_BYTES:
            result.update(data=[], count=0, truncated=True)
        return result

    remaining = _MAX_RESULT_BYTES - _json_size(result)
    for series in raw[:limit]:
        remaining -= bool(data)
        size = _json_size(series)
        if size <= remaining:
            data.append(series)
            remaining -= size
            continue
        # 一条矩阵序列本身也可能超限，保留标签与能容纳的连续样本前缀。
        if kind == "matrix":
            points: list[JsonValue] = []
            partial = {"metric": series["metric"], "values": points}
            remaining -= _json_size(partial)
            for point in series["values"]:
                remaining -= _json_size(point) + bool(points)
                if remaining < 0:
                    break
                points.append(point)
            if points:
                data.append(partial)
        result["truncated"] = True
        break
    result["count"] = len(data)
    if len(data) < len(raw):
        result["truncated"] = True
    return result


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

    def __init__(self, client: PrometheusClient, *, clock: Callable[[], datetime] = _now) -> None:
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
            instant = _format_time(arguments["time"] or self._clock())
            timing = {"time": instant}
            response = self._client.query(
                query=query, time=instant, limit=limit + 1, timeout_seconds=timeout_seconds
            )
        else:
            if arguments["window_minutes"] is not None:
                end = self._clock().astimezone(UTC)
                start = end - timedelta(minutes=arguments["window_minutes"])
            else:
                start, end = arguments["start"], arguments["end"]
            first, last = _format_time(start), _format_time(end)
            timing = {"start": first, "end": last, "step_seconds": step}
            response = self._client.query_range(
                query=query,
                start=first,
                end=last,
                step_seconds=step,
                limit=limit + 1,
                timeout_seconds=timeout_seconds,
            )
        return _query_result(response, timing, limit)
