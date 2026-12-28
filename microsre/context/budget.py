"""单轮上下文的本地输入预算与预警状态。"""

from typing import Self

from pydantic import BaseModel, Field, model_validator


class ContextBudget(BaseModel, frozen=True, strict=True, extra="forbid", hide_input_in_errors=True):
    """显式配置的上下文窗口，输出预留和安全余量均以 Token 计。"""

    context_window: int = Field(gt=0)
    reserved_output_tokens: int = Field(default=0, ge=0)
    safety_margin: int = Field(default=0, ge=0)

    @model_validator(mode="after")
    def validate_reservations(self) -> Self:
        """两项预留后必须至少剩余一个输入 Token。"""
        if self.input_budget_tokens <= 0:
            raise ValueError("输出预留和安全余量之和必须小于上下文窗口")
        return self

    @property
    def input_budget_tokens(self) -> int:
        """计算全部消息和工具定义共同可用的输入预算。"""
        return self.context_window - self.reserved_output_tokens - self.safety_margin


# 未指定上下文窗口时仍需执行预算检查。冻结的预算只保存容量，不包含会话状态。
DEFAULT_CONTEXT_BUDGET = ContextBudget(context_window=131_072)
DEFAULT_TOOL_RESULT_THRESHOLD_TOKENS = 2048
