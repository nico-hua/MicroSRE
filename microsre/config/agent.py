"""不含模型凭据的 Agent 执行配置。"""

from pydantic import BaseModel, Field, ValidationError

from microsre.config.loader import read_dotenv
from microsre.context.budget import (
    DEFAULT_CONTEXT_BUDGET,
    DEFAULT_TOOL_RESULT_THRESHOLD_TOKENS,
    ContextBudget,
)
from microsre.llm.exceptions import LLMConfigurationError

DEFAULT_MAX_STEPS = 10
DEFAULT_MAX_RETRIES = 2
_AGENT_KEYS = {
    "max_steps": "AGENT_MAX_STEPS",
    "max_retries": "LLM_MAX_RETRIES",
    "tool_result_compression_threshold_tokens": "LLM_TOOL_RESULT_COMPRESSION_THRESHOLD_TOKENS",
    "summary_max_tokens": "DEFAULT_SUMMARY_MAX_TOKENS",
    "recent_history_ratio": "DEFAULT_RECENT_HISTORY_RATIO",
}
_BUDGET_KEYS = {
    "context_window": "LLM_CONTEXT_WINDOW",
    "reserved_output_tokens": "LLM_RESERVED_OUTPUT_TOKENS",
    "safety_margin": "LLM_CONTEXT_SAFETY_MARGIN",
}
AGENT_CONFIG_KEYS = (*_AGENT_KEYS.values(), *_BUDGET_KEYS.values())


class AgentConfig(BaseModel, frozen=True, strict=True, extra="forbid", hide_input_in_errors=True):
    """一次装配使用的不可变运行参数，直接构造时不读取配置文件。"""

    max_steps: int = Field(default=DEFAULT_MAX_STEPS, gt=0)
    max_retries: int = Field(default=DEFAULT_MAX_RETRIES, ge=0)
    context_budget: ContextBudget = DEFAULT_CONTEXT_BUDGET
    tool_result_compression_threshold_tokens: int = Field(
        default=DEFAULT_TOOL_RESULT_THRESHOLD_TOKENS, gt=0
    )
    summary_max_tokens: int = Field(default=1024, gt=0)
    recent_history_ratio: float = Field(default=0.5, gt=0, lt=1, allow_inf_nan=False)


def _read_budget(values: dict[str, str | None]) -> ContextBudget:
    """未声明预算时使用默认窗口，自定义预留时仍须明确容量。"""
    fields: dict[str, int] = {}
    for name, key in _BUDGET_KEYS.items():
        if key not in values:
            continue
        value = (values[key] or "").strip()
        try:
            if not value.isdecimal():
                raise ValueError
            fields[name] = int(value)
        except ValueError:
            raise LLMConfigurationError(f"请检查模型配置：{key}") from None
    if not fields:
        return DEFAULT_CONTEXT_BUDGET
    try:
        return ContextBudget.model_validate(fields)
    except ValidationError as exc:
        # 跨字段错误的 loc 为空，此时只列显式参与校验的配置名，绝不拼接输入值。
        names = {str(loc[0]) for issue in exc.errors(include_input=False) if (loc := issue["loc"])}
        if not names or "context_window" not in fields:
            names.update(fields)
        keys = [key for name, key in _BUDGET_KEYS.items() if name in names]
        raise LLMConfigurationError("请检查模型配置：" + "、".join(keys)) from None


def parse_agent_config(values: dict[str, str | None], max_steps: int | None = None) -> AgentConfig:
    """从同一份文件快照提取运行参数，CLI 轮数优先于文件中的值。"""
    fields: dict[str, object] = {"context_budget": _read_budget(values)}
    for name, key in _AGENT_KEYS.items():
        if name == "max_steps" and max_steps is not None:
            fields[name] = max_steps
        elif key in values:
            value = (values[key] or "").strip()
            try:
                if name == "recent_history_ratio":
                    fields[name] = float(value)
                elif value.isdecimal():
                    fields[name] = int(value)
                else:
                    raise ValueError
            except ValueError:
                raise LLMConfigurationError(f"请检查配置：{key}") from None
    try:
        return AgentConfig.model_validate(fields)
    except ValidationError as exc:
        names = [_AGENT_KEYS[str(issue["loc"][0])] for issue in exc.errors(include_input=False)]
        raise LLMConfigurationError("请检查配置：" + "、".join(names)) from None


def load_agent_config(max_steps: int | None = None) -> AgentConfig:
    """单独加载运行配置，无需模型凭据。"""
    return parse_agent_config(read_dotenv(), max_steps)


def resolve_max_steps(cli_value: int | None = None) -> int:
    """单独解析轮数时不校验其余模型与上下文配置。"""
    if cli_value is not None:
        return parse_agent_config({}, cli_value).max_steps
    try:
        values = read_dotenv()
    except LLMConfigurationError:
        raise LLMConfigurationError("无法读取 AGENT_MAX_STEPS，请检查 .env 文件") from None
    key = "AGENT_MAX_STEPS"
    return parse_agent_config({key: values[key]} if key in values else {}).max_steps
