"""与模型供应商无关的用量和调查统计。"""

from fractions import Fraction

from pydantic import BaseModel, Field

from microsre.context.budget import BudgetStatus, BudgetUsage


class TokenUsage(BaseModel, extra="forbid", strict=True):
    """服务端报告的 Token 数量，未报告的字段保留为空。"""

    prompt_tokens: int | None = Field(default=None, ge=0)
    completion_tokens: int | None = Field(default=None, ge=0)
    total_tokens: int | None = Field(default=None, ge=0)

    def accumulate(self, usage: "TokenUsage | None") -> bool:
        """累加本次已报告的字段，返回本次是否完整，不从其他字段推算总量。"""
        if usage is None:
            return False
        complete = True
        for field, count in usage:
            if count is None:
                complete = False
            else:
                setattr(self, field, (getattr(self, field) or 0) + count)
        return complete


class ContextRound(BaseModel, extra="forbid"):
    """一个逻辑轮次的输入估算、实际请求次数和服务端用量，不保存消息正文。"""

    round_number: int
    message_count: int
    tool_count: int
    system_tokens: int = 0
    user_tokens: int = 0
    assistant_tokens: int = 0
    summary_tokens: int = 0
    tool_definition_tokens: int = 0
    tool_result_tokens_by_name: dict[str, int] = Field(default_factory=dict)
    compressed_result_count: int = Field(default=0, ge=0)
    saved_tokens: int = Field(default=0, ge=0)
    model_request_count: int = 0
    retry_count: int = 0
    usage: TokenUsage = Field(default_factory=TokenUsage)
    budget: BudgetUsage | None = None

    @property
    def tool_result_tokens(self) -> int:
        """汇总本轮输入中所有成功和失败的历史工具结果。"""
        return sum(self.tool_result_tokens_by_name.values())

    @property
    def estimated_input_tokens(self) -> int:
        """按互不重叠的输入类别求和，历史摘要单独计量。"""
        return (
            self.system_tokens
            + self.user_tokens
            + self.assistant_tokens
            + self.summary_tokens
            + self.tool_definition_tokens
            + self.tool_result_tokens
        )

    @property
    def tool_result_ratio(self) -> float:
        """返回工具结果占本轮估算输入的比例，估算总量为零时返回零。"""
        total = self.estimated_input_tokens
        return self.tool_result_tokens / total if total else 0.0

    @property
    def estimated_input_tokens_before_compression(self) -> int:
        """还原本轮不压缩工具结果时的完整输入估算。"""
        return self.estimated_input_tokens + self.saved_tokens

    @property
    def savings_ratio(self) -> float:
        """以本轮完整输入估算为分母，零输入时不报告节省。"""
        before = self.estimated_input_tokens_before_compression
        return self.saved_tokens / before if before else 0.0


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
    context_rounds: list[ContextRound] = Field(default_factory=list)
    compression_enabled: bool = False
    history_compaction_count: int = 0
    summary_request_count: int = 0
    summary_retry_count: int = 0
    summary_usage: TokenUsage = Field(default_factory=TokenUsage)
    summary_usage_complete: bool = True

    @property
    def peak_context(self) -> ContextRound | None:
        """返回估算输入最大的轮次，并列时取最早一轮。"""
        return max(self.context_rounds, key=lambda row: row.estimated_input_tokens, default=None)

    @property
    def peak_reported_input_tokens(self) -> int | None:
        """只比较服务端实际报告的单轮输入，全部缺失时保留未知。"""
        counts = (row.usage.prompt_tokens for row in self.context_rounds)
        return max((count for count in counts if count is not None), default=None)

    @property
    def cumulative_estimated_input_tokens(self) -> int:
        """累计每轮发送的上下文，重复出现的历史计入各轮，同轮重试只算一次。"""
        return sum(row.estimated_input_tokens for row in self.context_rounds)

    @property
    def compressed_result_count(self) -> int:
        """累计各轮输入中压缩结果的展示次数，包括再次发送的历史。"""
        return sum(row.compressed_result_count for row in self.context_rounds)

    @property
    def saved_tokens(self) -> int:
        """按逻辑轮次累计节省的估算输入，重试不重复计算。"""
        return sum(row.saved_tokens for row in self.context_rounds)

    @property
    def cumulative_estimated_input_tokens_before_compression(self) -> int:
        """按轮累计使用完整结果时的输入估算。"""
        return self.cumulative_estimated_input_tokens + self.saved_tokens

    @property
    def savings_ratio(self) -> float:
        """以累计完整输入为分母，不对各轮比例取算术平均。"""
        before = self.cumulative_estimated_input_tokens_before_compression
        return self.saved_tokens / before if before else 0.0

    @property
    def peak_budget_round(self) -> ContextRound | None:
        """取估算使用率最高的一轮，未配置预算时不提供峰值。"""
        peak = None
        highest = Fraction(-1)
        for row in self.context_rounds:
            budget = row.budget
            if budget is None:
                continue
            # 超出一个 Token 也要选中正确轮次，不能让浮点舍入制造并列。
            ratio = Fraction(budget.estimated_input_tokens, budget.input_budget_tokens)
            if ratio > highest:
                peak = row
                highest = ratio
        return peak

    def _count_budget_rounds(self, status: BudgetStatus) -> int | None:
        """仅统计配置了预算的逻辑轮次，区分未启用与零次。"""
        budgets = [row.budget for row in self.context_rounds if row.budget is not None]
        return sum(item.status == status for item in budgets) if budgets else None

    @property
    def warning_rounds(self) -> int | None:
        """返回预警轮数，不包含超出预算的轮次。"""
        return self._count_budget_rounds("warning")

    @property
    def exceeded_rounds(self) -> int | None:
        """返回估算输入严格超过预算的轮数。"""
        return self._count_budget_rounds("exceeded")

    def record_round(
        self, context: ContextRound, *, attempts: int, usage: TokenUsage | None
    ) -> None:
        """一轮只记录一份输入，实际请求次数包括成功前的失败尝试。"""
        if type(attempts) is not int or attempts < 1:
            raise ValueError("实际请求次数必须为正整数")
        context.model_request_count = attempts
        context.retry_count = attempts - 1
        if usage is not None:
            context.usage = usage.model_copy()
        self.context_rounds.append(context)
        self.model_call_count += 1
        self.model_request_count += attempts
        self.retry_count += context.retry_count
        # 最终回复即使完整报告了用量，也无法补齐先前失败请求的用量。
        if context.retry_count:
            self.usage_complete = False
        self.record_usage(usage)

    def record_usage(self, usage: TokenUsage | None) -> None:
        """合并调查中主模型及摘要请求的已知用量。"""
        if not self.usage.accumulate(usage):
            self.usage_complete = False

    def record_summary(self, *, attempts: int, usage: TokenUsage | None) -> None:
        """摘要请求另计，包含最终失败、重试以及本地校验未通过的回复。"""
        self.summary_request_count += attempts
        self.summary_retry_count += attempts - 1
        self.record_usage(usage)
        if not self.summary_usage.accumulate(usage) or attempts > 1:
            self.summary_usage_complete = self.usage_complete = False
