"""验证输入预算及预留约束。"""

import pytest
from pydantic import ValidationError

from microsre.context.budget import ContextBudget


def test_input_budget() -> None:
    """输出及安全余量各扣除一次，允许只剩一个输入 Token。"""
    assert (
        ContextBudget(
            context_window=130, reserved_output_tokens=20, safety_margin=10
        ).input_budget_tokens
        == 100
    )
    assert ContextBudget(context_window=10, reserved_output_tokens=9).input_budget_tokens == 1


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
