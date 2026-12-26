"""按需读取模型配置和执行限制，导入模块时不访问凭据。"""

from typing import Annotated

from dotenv import dotenv_values
from pydantic import (
    AnyHttpUrl,
    Field,
    SecretStr,
    StringConstraints,
    ValidationError,
    field_validator,
)
from pydantic_settings import (
    BaseSettings,
    InitSettingsSource,
    PydanticBaseSettingsSource,
    SettingsConfigDict,
    SettingsError,
)

from microsre.agent.budget import ExecutionLimits
from microsre.llm.exceptions import LLMConfigurationError

_LIMIT_KEYS = {
    "max_steps": "AGENT_MAX_STEPS",
    "max_tool_calls": "AGENT_MAX_TOOL_CALLS",
    "max_total_tokens": "AGENT_MAX_TOTAL_TOKENS",
    "timeout_seconds": "AGENT_TIMEOUT_SECONDS",
    "tool_timeout_seconds": "TOOL_TIMEOUT_SECONDS",
    "max_retries": "LLM_MAX_RETRIES",
}


def _read_dotenv() -> dict[str, str | None]:
    """只读取当前目录的配置文件，禁用可能引入系统变量的插值。"""
    return dotenv_values(".env", encoding="utf-8-sig", interpolate=False)


def _parse_limits(values: dict[str, str | None], max_steps: int | None) -> ExecutionLimits:
    """将文件字符串转成数字，默认值和取值范围由执行限制模型统一管理。"""
    fields: dict[str, int | float] = {}
    if max_steps is not None:
        fields["max_steps"] = max_steps

    for name, key in _LIMIT_KEYS.items():
        # 命令行已提供轮数时，不解析文件中被覆盖的值。
        if name in fields or key not in values:
            continue
        value = (values[key] or "").strip()
        if name == "max_total_tokens" and not value:
            continue
        try:
            if name.endswith("_seconds"):
                fields[name] = float(value)
            elif value.isdecimal():
                fields[name] = int(value)
            else:
                raise ValueError
        except ValueError:
            raise LLMConfigurationError(f"请检查执行限制：{key}") from None

    try:
        return ExecutionLimits.model_validate(fields)
    except ValidationError as exc:
        keys = [_LIMIT_KEYS[str(issue["loc"][0])] for issue in exc.errors(include_input=False)]
        raise LLMConfigurationError("请检查执行限制：" + "、".join(keys)) from None


def load_execution_limits(max_steps: int | None = None) -> ExecutionLimits:
    """读取当前目录的执行限制，命令行只覆盖轮数，不影响其他约束。"""
    try:
        values = _read_dotenv()
    except (OSError, UnicodeError):
        raise LLMConfigurationError("无法读取执行限制，请检查当前目录的 .env 文件") from None
    return _parse_limits(values, max_steps)


def resolve_max_steps(cli_value: int | None = None) -> int:
    """只解析最大轮数，兼容无需读取其他执行限制的调用方。"""
    if cli_value is not None:
        return _parse_limits({}, cli_value).max_steps
    try:
        values = _read_dotenv()
    except (OSError, UnicodeError):
        raise LLMConfigurationError("无法读取 AGENT_MAX_STEPS，请检查 .env 文件") from None
    key = _LIMIT_KEYS["max_steps"]
    return _parse_limits({key: values[key]} if key in values else {}, None).max_steps


class LLMSettings(BaseSettings):
    """模型配置仅来自当前工作目录的 .env。"""

    model_config = SettingsConfigDict(hide_input_in_errors=True)

    api_key: SecretStr = Field(repr=False)
    base_url: AnyHttpUrl
    model: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]
    timeout_seconds: float = Field(default=30.0, gt=0, allow_inf_nan=False)

    @classmethod
    def settings_customise_sources(
        cls,
        settings_cls: type[BaseSettings],
        init_settings: PydanticBaseSettingsSource,
        env_settings: PydanticBaseSettingsSource,
        dotenv_settings: PydanticBaseSettingsSource,
        file_secret_settings: PydanticBaseSettingsSource,
    ) -> tuple[PydanticBaseSettingsSource, ...]:
        """仅向设置模型提供文件中声明的 LLM 字段，不允许环境变量补缺。"""
        values = _read_dotenv()
        fields = {}
        for name in settings_cls.model_fields:
            key = f"LLM_{name.upper()}"
            if key in values:
                value = values[key]
                if value and "${" in value:
                    raise LLMConfigurationError(f"{key} 不支持变量插值")
                fields[name] = value
        return (InitSettingsSource(settings_cls, fields),)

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


# CLI 只展示已知配置名，避免把异常原文中的配置值写入终端。
CONFIG_KEYS = (*_LIMIT_KEYS.values(), *(f"LLM_{name.upper()}" for name in LLMSettings.model_fields))


def load_llm_settings() -> LLMSettings:
    """按需加载配置，失败时只提示需要检查的变量名。"""
    try:
        return LLMSettings()
    except ValidationError as exc:
        fields = [
            f"LLM_{str(issue['loc'][0]).upper()}" for issue in exc.errors(include_input=False)
        ]
        raise LLMConfigurationError("请检查模型配置：" + "、".join(fields)) from None
    except (SettingsError, OSError, UnicodeError):
        raise LLMConfigurationError("无法读取模型配置，请检查当前目录的 .env 文件") from None
