"""指标和日志范围查询共用的时间参数与 UTC 表示。"""

import re
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Annotated, Any

from pydantic import BeforeValidator

from microsre.tools.base import ToolArgumentError

_RFC3339 = re.compile(
    r"[0-9]{4}-[0-9]{2}-[0-9]{2}[Tt][0-9]{2}:[0-9]{2}:[0-9]{2}(?:\.[0-9]+)?"
    r"(?:[Zz]|[+-](?:[01][0-9]|2[0-3]):[0-5][0-9])"
)


def parse_utc(value: object) -> datetime:
    """只接受带时区的 RFC3339 字符串，判重前转换为 UTC。"""
    if isinstance(value, str) and _RFC3339.fullmatch(value):
        try:
            return datetime.fromisoformat(value.upper()).astimezone(UTC)
        except (ValueError, OverflowError):
            pass
    raise ToolArgumentError(hint="请使用带时区的 RFC3339 时间。")


UTCTime = Annotated[datetime, BeforeValidator(parse_utc)]


def validate_window(
    start: datetime | None, end: datetime | None, window_minutes: int | None
) -> timedelta | None:
    """检查互斥和跨度，尚未指定时间时交给工具决定默认行为。"""
    if start is None and end is None:
        return timedelta(minutes=window_minutes) if window_minutes is not None else None
    if start is None or end is None:
        raise ToolArgumentError(hint="start 和 end 必须成对提供。")
    if window_minutes is not None:
        raise ToolArgumentError(hint="start/end 和 window_minutes 只能选一组。")
    span = end - start
    if not timedelta(0) < span <= timedelta(hours=1):
        raise ToolArgumentError(hint="start 必须早于 end，查询跨度不能超过 60 分钟。")
    return span


def format_time(value: datetime) -> str:
    """请求和结果使用同一个 UTC 时间，方便按时间复查。"""
    return value.astimezone(UTC).isoformat().replace("+00:00", "Z")


def utc_now() -> datetime:
    """读取本次工具开始执行时的 UTC 时钟。"""
    return datetime.now(UTC)


def resolve_window(arguments: dict[str, Any], clock: Callable[[], datetime]) -> tuple[str, str]:
    """在实际执行时只读一次时钟，使请求和回填的时间范围完全一致。"""
    if arguments["window_minutes"] is not None:
        end = clock().astimezone(UTC)
        start = end - timedelta(minutes=arguments["window_minutes"])
    else:
        start, end = arguments["start"], arguments["end"]
    return format_time(start), format_time(end)
