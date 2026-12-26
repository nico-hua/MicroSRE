"""与模型供应商无关的用量和调查统计。"""

from pydantic import BaseModel, Field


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
