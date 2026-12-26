"""将指标发现请求和有界结果适配到统一工具接口。"""

import json
from typing import Any

from pydantic import BaseModel, Field, JsonValue, field_validator

from microsre.tools.base import Tool, resolve_tool_timeout
from microsre.tools.prometheus.client import PrometheusClient

_MAX_RESULT_BYTES = 16 * 1024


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
        remaining = _MAX_RESULT_BYTES - len(json.dumps(result, separators=(",", ":")))
        for name in names[:limit]:
            size = len(json.dumps(name, ensure_ascii=False).encode("utf-8")) + bool(metrics)
            if size > remaining:
                break
            metrics.append(name)
            remaining -= size
        result["count"] = len(metrics)
        result["truncated"] = len(names) > len(metrics)
        return result
