"""将本机 Compose 项目的当前状态和历史事件分开提供给模型。"""

from collections.abc import Callable
from datetime import datetime
from typing import Any, Self

from pydantic import BaseModel, Field, JsonValue, model_validator

from microsre.tools.base import Tool, resolve_tool_timeout
from microsre.tools.common.results import bounded_result
from microsre.tools.common.sanitize import clean_text
from microsre.tools.common.time import (
    UTCTime,
    format_time,
    resolve_window,
    utc_now,
    validate_window,
)
from microsre.tools.docker.client import SERVICE_PATTERN, DockerClient


class GetContainersParams(BaseModel, extra="forbid", strict=True):
    """只允许按精确的 Compose 服务名筛选，项目和连接端点不可覆盖。"""

    service: str | None = Field(None, pattern=SERVICE_PATTERN, description="可选的 Compose 服务名")


class GetContainerEventsParams(GetContainersParams):
    """校验历史窗口和条数，相对时间保留到实际执行时解析。"""

    start: UTCTime | None = Field(None, description="带时区的 RFC3339 起点，与 end 成对提供")
    end: UTCTime | None = Field(None, description="带时区的 RFC3339 终点，不能晚于当前时间")
    window_minutes: int | None = Field(None, ge=1, le=60, description="回溯分钟数，默认 5")
    limit: int = Field(20, ge=1, le=100, description="最多返回的事件数，最新的事件在前")

    @model_validator(mode="after")
    def validate_range(self) -> Self:
        """禁止混用绝对与相对时间，最长回查一小时。"""
        if validate_window(self.start, self.end, self.window_minutes) is None:
            self.window_minutes = 5
        return self


class GetContainers(Tool):
    """读取当前容器快照，不从当前状态推断历史可用性。"""

    name = "get_containers"
    description = (
        "查看本机已配置 Compose 项目中全部或指定服务的容器实例，包含已停止实例。"
        "observed_at 为快照时间，health 为空表示无健康状态。"
        "同一 container_id 可同时有上次退出和本次启动时间，不能据此断言容器被替换。"
        "运行中不能证明业务正常，restart_count 为零也不能排除停机。"
    )
    parameters: type[BaseModel] = GetContainersParams
    supports_concurrency = True
    provides_evidence = True

    def __init__(self, client: DockerClient, *, clock: Callable[[], datetime] = utc_now) -> None:
        """注入只读客户端及快照时钟。"""
        self._client = client
        self._clock = clock

    def execute(self, arguments: dict[str, Any]) -> JsonValue:
        """直接调用也使用严格参数校验及工具超时。"""
        params = GetContainersParams.model_validate(arguments)
        return self.execute_with_timeout(
            params.model_dump(), timeout_seconds=resolve_tool_timeout(self)
        )

    def execute_with_timeout(
        self, arguments: dict[str, Any], *, timeout_seconds: float
    ) -> JsonValue:
        """读取完成后标记观测时间，按字节限制保留完整容器记录。"""
        data = self._client.list_containers(
            service=arguments["service"], timeout_seconds=timeout_seconds
        )
        return bounded_result(
            "docker",
            "containers",
            {
                "project": clean_text(self._client.project),
                "observed_at": format_time(self._clock()),
            },
            data,
            len(data),
        )


class GetContainerEvents(Tool):
    """按历史窗口回查容器事件，保留已删除实例的可用证据。"""

    name = "get_container_events"
    description = (
        "回查本机已配置 Compose 项目的容器启停、退出、OOM 和健康状态事件，可按服务筛选。"
        "默认最近 5 分钟，使用 window_minutes 或成对 start、end 指定最多 60 分钟。"
        "按时间倒序。history_limited=true 表示 Docker 历史有限，空结果不能排除故障。"
        "truncated=true 表示本地裁剪。"
    )
    parameters: type[BaseModel] = GetContainerEventsParams
    supports_concurrency = True
    provides_evidence = True

    def __init__(self, client: DockerClient, *, clock: Callable[[], datetime] = utc_now) -> None:
        """注入只读客户端及执行时钟。"""
        self._client = client
        self._clock = clock

    def execute(self, arguments: dict[str, Any]) -> JsonValue:
        """直接调用也按相同的历史查询规则校验参数。"""
        params = GetContainerEventsParams.model_validate(arguments)
        return self.execute_with_timeout(
            params.model_dump(), timeout_seconds=resolve_tool_timeout(self)
        )

    def execute_with_timeout(
        self, arguments: dict[str, Any], *, timeout_seconds: float
    ) -> JsonValue:
        """用同一时钟快照校验截止时间，防止历史查询变成事件监听。"""
        now = self._clock()
        start, end = resolve_window(arguments, lambda: now)
        data = self._client.get_events(
            service=arguments["service"],
            start=start,
            end=end,
            timeout_seconds=timeout_seconds,
            now=now,
        )
        return bounded_result(
            "docker",
            "container_events",
            {
                "project": clean_text(self._client.project),
                "start": start,
                "end": end,
                "history_limited": True,
            },
            data,
            arguments["limit"],
        )
