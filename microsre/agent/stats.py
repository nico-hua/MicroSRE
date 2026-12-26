"""与模型供应商无关的用量和调查统计。"""

import json

from pydantic import BaseModel, Field


class ConsecutiveCalls:
    """单次调查内连续执行的同名同参工具记录。"""

    def __init__(self) -> None:
        """每次调查独立计数，不保存完整工具调用历史。"""
        self._last: tuple[str, str] | None = None
        self._count = 0

    def is_duplicate(self, name: str, params: BaseModel) -> bool:
        """按补齐默认值后的参数判重，拒绝第四次及以后连续重复的请求。"""
        signature = (name, json.dumps(params.model_dump(mode="json"), sort_keys=True))
        if signature != self._last:
            self._last = signature
            self._count = 0
        self._count += 1
        return self._count > 3


class TokenUsage(BaseModel, extra="forbid", strict=True):
    """服务端报告的 Token 数量，未报告的字段保留为空。"""

    prompt_tokens: int | None = Field(default=None, ge=0)
    completion_tokens: int | None = Field(default=None, ge=0)
    total_tokens: int | None = Field(default=None, ge=0)


class ExecutionStats(BaseModel, extra="forbid"):
    """每次调查独立计数，模型重试和工具拒绝都与正常执行分开记录。"""

    model_call_count: int = 0
    model_request_count: int = 0
    tool_call_count: int = 0
    tool_execution_count: int = 0
    retry_count: int = 0
    elapsed_seconds: float = 0.0
    usage: TokenUsage = Field(default_factory=TokenUsage)
    usage_complete: bool = True

    def record_usage(self, usage: TokenUsage | None) -> None:
        """只累加已报告的各项数值，不从其他字段推算缺失的总量。"""
        if usage is None:
            self.usage_complete = False
            return
        for field, count in usage:
            if count is None:
                self.usage_complete = False
            else:
                previous = getattr(self.usage, field)
                setattr(self.usage, field, (previous or 0) + count)
