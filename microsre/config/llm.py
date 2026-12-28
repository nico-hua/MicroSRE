"""加载并校验模型客户端配置。"""

from typing import Annotated, Any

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
    PydanticBaseSettingsSource,
    SettingsConfigDict,
)

from microsre.config.agent import DEFAULT_MAX_RETRIES, parse_agent_config
from microsre.config.loader import read_dotenv
from microsre.llm.exceptions import LLMConfigurationError

_MODEL_KEYS = {
    "api_key": "LLM_API_KEY",
    "base_url": "LLM_BASE_URL",
    "model": "LLM_MODEL",
    "timeout_seconds": "LLM_TIMEOUT_SECONDS",
}
LLM_CONFIG_KEYS = tuple(_MODEL_KEYS.values())


class LLMSettings(BaseSettings):
    """传给模型客户端的连接参数和已校验的重试次数。"""

    model_config = SettingsConfigDict(hide_input_in_errors=True)

    api_key: SecretStr = Field(repr=False)
    base_url: AnyHttpUrl
    model: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]
    timeout_seconds: float = Field(default=30.0, gt=0, allow_inf_nan=False)
    max_retries: int = Field(default=DEFAULT_MAX_RETRIES, ge=0, strict=True)

    @classmethod
    def settings_customise_sources(
        cls,
        settings_cls: type[BaseSettings],
        init_settings: PydanticBaseSettingsSource,
        env_settings: PydanticBaseSettingsSource,
        dotenv_settings: PydanticBaseSettingsSource,
        file_secret_settings: PydanticBaseSettingsSource,
    ) -> tuple[PydanticBaseSettingsSource, ...]:
        """仅使用加载器显式提供的值，禁止回退到系统环境变量。"""
        return (init_settings,)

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


def parse_llm_settings(values: dict[str, str | None], *, max_retries: int) -> LLMSettings:
    """只传递连接配置和模型重试次数，禁止空值回退及变量插值。"""
    fields: dict[str, Any] = {"max_retries": max_retries}
    for name, key in _MODEL_KEYS.items():
        if key in values:
            value = values[key] or ""
            if "${" in value:
                raise LLMConfigurationError(f"{key} 不支持变量插值")
            fields[name] = value
    try:
        return LLMSettings(**fields)
    except ValidationError as exc:
        names = [
            _MODEL_KEYS[str(loc[0])]
            for issue in exc.errors(include_input=False)
            if (loc := issue["loc"]) and loc[0] in _MODEL_KEYS
        ]
        raise LLMConfigurationError("请检查模型配置：" + "、".join(names)) from None


def load_llm_settings() -> LLMSettings:
    """独立使用模型客户端时按需加载当前目录的配置。"""
    values = read_dotenv()
    # 单独构建模型客户端时，只需解析运行配置中的重试策略。
    retry = {key: value for key, value in values.items() if key == "LLM_MAX_RETRIES"}
    return parse_llm_settings(values, max_retries=parse_agent_config(retry).max_retries)
