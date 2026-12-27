"""验证上下文预算的严格配置、精确边界和逻辑轮次汇总。"""

import pytest
from pydantic import ValidationError

from microsre.agent.stats import ContextRound, ExecutionStats
from microsre.context.budget import ContextBudget


@pytest.mark.parametrize(
    ("estimate", "status", "remaining", "exceeded"),
    [
        (0, "normal", 100, 0),
        (79, "normal", 21, 0),
        (80, "warning", 20, 0),
        (99, "warning", 1, 0),
        (100, "warning", 0, 0),
        (101, "exceeded", 0, 1),
        (300, "exceeded", 0, 200),
    ],
)
def test_budget_thresholds(estimate: int, status: str, remaining: int, exceeded: int) -> None:
    """预留只扣一次，80% 和 100% 两个端点均属于预警。"""
    budget = ContextBudget(context_window=130, reserved_output_tokens=20, safety_margin=10)
    usage = budget.evaluate(estimate)
    assert usage.input_budget_tokens == budget.input_budget_tokens == 100
    assert usage.usage_ratio == estimate / 100
    assert usage.status == status
    assert (usage.remaining_tokens, usage.exceeded_tokens) == (remaining, exceeded)


@pytest.mark.parametrize(
    "invalid",
    [
        {"context_window": 0},
        {"context_window": True},
        {"context_window": "80"},
        {"context_window": 1.0},
        {"reserved_output_tokens": False},
        {"reserved_output_tokens": -1},
        {"safety_margin": -1},
        {"safety_margin": 0.5},
        {"reserved_output_tokens": 9, "safety_margin": 1},
        {"safety_margin": 11},
    ],
)
def test_invalid_budget(invalid: dict[str, object]) -> None:
    """程序调用也不能绕过整数类型和跨字段限制。"""
    with pytest.raises(ValidationError):
        ContextBudget.model_validate({"context_window": 10, **invalid})


@pytest.mark.parametrize("estimate", [-1, False, 1.0])
def test_invalid_estimate(estimate: int) -> None:
    """预算不接受负值或隐式整数转换。"""
    with pytest.raises(ValueError):
        ContextBudget(context_window=10).evaluate(estimate)


def test_single_token_and_unrounded_thresholds() -> None:
    """允许只剩一个输入 Token，临界值不受浮点舍入影响。"""
    budget = ContextBudget(context_window=10, reserved_output_tokens=9)
    assert budget.input_budget_tokens == 1
    assert budget.evaluate(1).status == "warning"
    large = ContextBudget(context_window=10**18)
    assert large.evaluate(8 * 10**17 - 1).status == "normal"
    assert large.evaluate(10**18 + 1).status == "exceeded"


def test_empty_stats_have_no_budget_summary() -> None:
    """没有任何预算样本时不展示虚假的零使用量。"""
    stats = ExecutionStats()
    assert stats.peak_budget_round is None
    assert stats.warning_rounds is stats.exceeded_rounds is None


def test_peak_uses_exact_ratio_and_keeps_first_tie() -> None:
    """两个比例经浮点舍入相等时，仍应找出真实超出预算的最早轮次。"""
    budget = ContextBudget(context_window=10**18)
    stats = ExecutionStats()
    for index, extra in enumerate((0, 1, 1), start=1):
        count = budget.input_budget_tokens + extra
        row = ContextRound(
            round_number=index,
            message_count=1,
            tool_count=0,
            user_tokens=count,
            budget=budget.evaluate(count),
        )
        stats.context_rounds.append(row)
    assert stats.peak_budget_round is stats.context_rounds[1]
    assert (stats.warning_rounds, stats.exceeded_rounds) == (1, 2)
