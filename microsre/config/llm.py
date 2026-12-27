"""加载并校验模型客户端配置。"""

from typing import Annotated, Self

from pydantic import (
    AnyHttpUrl,
    Field,
    SecretStr,
    StringConstraints,
    ValidationError,
    field_validator,
    model_validator,
)
from pydantic_settings import (
    BaseSettings,
    InitSettingsSource,
    PydanticBaseSettingsSource,
    SettingsConfigDict,
    SettingsError,
)

from microsre.config.loader import read_dotenv
from microsre.context.budget import ContextBudget
from microsre.llm.exceptions import LLMConfigurationError

_BUDGET_KEYS = {
    "context_window": "LLM_CONTEXT_WINDOW",
    "reserved_output_tokens": "LLM_RESERVED_OUTPUT_TOKENS",
    "safety_margin": "LLM_CONTEXT_SAFETY_MARGIN",
}
_MODEL_KEYS = {
    "api_key": "LLM_API_KEY",
    "base_url": "LLM_BASE_URL",
    "model": "LLM_MODEL",
    "timeout_seconds": "LLM_TIMEOUT_SECONDS",
    "max_retries": "LLM_MAX_RETRIES",
    "tool_result_compression_threshold_tokens": "LLM_TOOL_RESULT_COMPRESSION_THRESHOLD_TOKENS",
    "history_compaction_enabled": "LLM_HISTORY_COMPACTION_ENABLED",
    "summary_max_tokens": "DEFAULT_SUMMARY_MAX_TOKENS",
    "recent_history_ratio": "DEFAULT_RECENT_HISTORY_RATIO",
}
LLM_CONFIG_KEYS = (*_MODEL_KEYS.values(), *_BUDGET_KEYS.values())


def _read_budget(values: dict[str, str | None]) -> ContextBudget | None:
    """只用文件中显式出现的预算项，哪怕预留为零也必须同时提供窗口。"""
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
        return None
    try:
        return ContextBudget.model_validate(fields)
    except ValidationError as exc:
        # 跨字段错误的 loc 为空，此时只列显式参与校验的配置名，绝不拼接输入值。
        names = {str(loc[0]) for issue in exc.errors(include_input=False) if (loc := issue["loc"])}
        if not names or "context_window" not in fields:
            names.update(fields)
        keys = [key for name, key in _BUDGET_KEYS.items() if name in names]
        raise LLMConfigurationError("请检查模型配置：" + "、".join(keys)) from None


class LLMSettings(BaseSettings):
    """模型配置仅来自当前工作目录的 .env。"""

    model_config = SettingsConfigDict(hide_input_in_errors=True)

    api_key: SecretStr = Field(repr=False)
    base_url: AnyHttpUrl
    model: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]
    timeout_seconds: float = Field(default=30.0, gt=0, allow_inf_nan=False)
    max_retries: int = Field(default=2, ge=0, strict=True)
    context_budget: ContextBudget | None = None
    tool_result_compression_threshold_tokens: int | None = Field(default=None, ge=1, strict=True)
    history_compaction_enabled: bool = Field(default=False, strict=True)
    summary_max_tokens: int = Field(default=1024, gt=0, strict=True)
    recent_history_ratio: float = Field(default=0.5, gt=0, lt=1, allow_inf_nan=False)

    @classmethod
    def settings_customise_sources(
        cls,
        settings_cls: type[BaseSettings],
        init_settings: PydanticBaseSettingsSource,
        env_settings: PydanticBaseSettingsSource,
        dotenv_settings: PydanticBaseSettingsSource,
        file_secret_settings: PydanticBaseSettingsSource,
    ) -> tuple[PydanticBaseSettingsSource, ...]:
        """仅加载文件中明确映射的字段，不允许环境变量补缺。"""
        values = read_dotenv()
        fields: dict[str, object] = {"context_budget": _read_budget(values)}
        for name, key in _MODEL_KEYS.items():
            if key in values:
                # 只有缺省才用默认值，文件中仅写键名时按显式空值校验。
                value = values[key] or ""
                if "${" in value:
                    raise LLMConfigurationError(f"{key} 不支持变量插值")
                fields[name] = value
        return (InitSettingsSource(settings_cls, fields),)

    @field_validator(
        "max_retries",
        "tool_result_compression_threshold_tokens",
        "summary_max_tokens",
        mode="before",
    )
    @classmethod
    def parse_integer(cls, value: object) -> object:
        """只转换纯数字文本，各字段分别校验下限。"""
        if isinstance(value, str) and value.strip().isdecimal():
            return int(value)
        return value

    @field_validator("history_compaction_enabled", mode="before")
    @classmethod
    def parse_history_switch(cls, value: object) -> object:
        """只接受明确的 true 或 false，避免误开启额外的模型调用。"""
        if isinstance(value, str):
            return {"true": True, "false": False}.get(value.strip().lower(), value)
        return value

    @model_validator(mode="after")
    def require_history_budget(self) -> Self:
        """历史压缩必须有可用窗口，错误仅提示涉及的配置名。"""
        if self.history_compaction_enabled and self.context_budget is None:
            raise LLMConfigurationError(
                "启用 LLM_HISTORY_COMPACTION_ENABLED 需要 LLM_CONTEXT_WINDOW"
            )
        return self

    @field_validator("api_key")
    @classmethod
    def validate_api_key(cls, key: SecretStr) -> SecretStr:
        """密钥将用于认证头，拒绝空值、空格和控制字符。"""
        value = key.get_secret_value()
        if not value or not value.isascii() or not value.isprintable() or " " in value:
            raise ValueError("密钥应为不含空格的可打印 ASCII 字符")
        return key

    @field_validator("base_url")
    @classmethod
    def validate_base_url(cls, url: AnyHttpUrl) -> AnyHttpUrl:
        """服务地址只保留协议、主机、端口和基础路径。"""
        if url.username or url.password or url.query is not None or url.fragment is not None:
            raise ValueError("基础地址不能包含凭据、查询参数或片段")
        return url


def load_llm_settings() -> LLMSettings:
    """按需加载配置，失败时只提示需要检查的变量名。"""
    try:
        return LLMSettings()
    except ValidationError as exc:
        fields = [
            _MODEL_KEYS[str(loc[0])]
            for issue in exc.errors(include_input=False)
            if (loc := issue["loc"]) and loc[0] in _MODEL_KEYS
        ]
        raise LLMConfigurationError("请检查模型配置：" + "、".join(fields)) from None
    except (SettingsError, OSError, UnicodeError):
        raise LLMConfigurationError("无法读取模型配置，请检查当前目录的 .env 文件") from None
