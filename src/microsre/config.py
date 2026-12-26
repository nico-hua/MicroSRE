"""按需读取模型配置和调查轮数，导入模块时不访问凭据。"""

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

from microsre.llm.exceptions import LLMConfigurationError


def _read_dotenv() -> dict[str, str | None]:
    """只读取当前目录的配置文件，禁用可能引入系统变量的插值。"""
    return dotenv_values(".env", encoding="utf-8-sig", interpolate=False)


def resolve_max_steps(cli_value: int | None = None) -> int:
    """优先采用命令行轮数，未指定时读取 .env，缺省为 10 轮。"""
    steps = cli_value
    if steps is None:
        try:
            value = _read_dotenv().get("AGENT_MAX_STEPS", "10")
            steps = int(value) if value and value.isdecimal() else None
        except (OSError, ValueError):
            raise LLMConfigurationError("无法读取 AGENT_MAX_STEPS，请检查 .env 文件") from None

    if type(steps) is not int or steps < 1:
        raise LLMConfigurationError("AGENT_MAX_STEPS 必须是正整数")
    return steps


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
