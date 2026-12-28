"""单轮上下文的本地输入预算与预警状态。"""

from dataclasses import dataclass
from typing import Literal, Self

from pydantic import BaseModel, Field, model_validator

BudgetStatus = Literal["normal", "warning", "exceeded"]


@dataclass(frozen=True, slots=True)
class BudgetUsage:
    """本轮输入与可用预算的比较，只从两项 Token 数派生状态和余量。"""

    input_budget_tokens: int
    estimated_input_tokens: int

    @property
    def usage_ratio(self) -> float:
        """保留超过 100% 的实际估算比例。"""
        return self.estimated_input_tokens / self.input_budget_tokens

    @property
    def status(self) -> BudgetStatus:
        """用整数比较边界，避免百分比显示精度改变预警分类。"""
        if self.estimated_input_tokens > self.input_budget_tokens:
            return "exceeded"
        if self.estimated_input_tokens * 5 >= self.input_budget_tokens * 4:
            return "warning"
        return "normal"

    @property
    def remaining_tokens(self) -> int:
        """返回本轮未用完的输入预算。"""
        return max(self.input_budget_tokens - self.estimated_input_tokens, 0)

    @property
    def exceeded_tokens(self) -> int:
        """返回估算输入超出预算的数量。"""
        return max(self.estimated_input_tokens - self.input_budget_tokens, 0)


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

    def evaluate(self, estimated_input_tokens: int) -> BudgetUsage:
        """仅比较本轮估算输入，不计入其他轮次或服务端报告的用量。"""
        if type(estimated_input_tokens) is not int or estimated_input_tokens < 0:
            raise ValueError("估算输入必须为非负整数")
        return BudgetUsage(self.input_budget_tokens, estimated_input_tokens)


# 未指定上下文窗口时仍需执行预算检查。冻结的预算只保存容量，不包含会话状态。
DEFAULT_CONTEXT_BUDGET = ContextBudget(context_window=131_072)
DEFAULT_TOOL_RESULT_THRESHOLD_TOKENS = 2048
