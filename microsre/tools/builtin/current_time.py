"""读取真实系统时钟的无参数工具。"""

from datetime import UTC, datetime
from typing import Any

from pydantic import BaseModel, JsonValue

from microsre.tools.base import Tool


class _NoArguments(BaseModel, extra="forbid", strict=True):
    """当前时间由系统决定，不接受模型传入的时间设置。"""


class GetCurrentTime(Tool):
    """读取本机当前 UTC 时间。"""

    name = "get_current_time"
    supports_concurrency = True
    description = "获取真实系统当前 UTC 时间，返回 ISO 8601 和 Unix 时间戳（秒）。"
    parameters: type[BaseModel] = _NoArguments

    def execute(self, arguments: dict[str, Any]) -> JsonValue:
        """用同一个整秒时刻生成两种表示，避免跨秒时结果不一致。"""
        now = datetime.now(UTC).replace(microsecond=0)
        return {
            "source": "system_clock",
            "iso8601": now.strftime("%Y-%m-%dT%H:%M:%SZ"),
            "unix_timestamp": int(now.timestamp()),
        }
