"""从同一份启动快照校验应用配置，不读取进程环境。"""

import re
from ipaddress import ip_address

from pydantic import BaseModel, Field, ValidationError, field_validator

from microsre.config.agent import AgentConfig, parse_agent_config
from microsre.config.llm import LLMSettings, parse_llm_settings
from microsre.config.loader import read_dotenv
from microsre.config.tools import ToolConfigurationError, ToolSettings, load_tool_settings
from microsre.llm.exceptions import LLMConfigurationError


class APISettings(BaseModel, frozen=True, strict=True, extra="forbid", hide_input_in_errors=True):
    """服务监听地址，默认仅接受本机连接。"""

    host: str = "127.0.0.1"
    port: int = Field(default=8000, ge=1, le=65535)

    @field_validator("host")
    @classmethod
    def validate_host(cls, host: str) -> str:
        """只接受 IP 地址或主机名，不允许 URL、端口和凭据。"""
        try:
            if "%" not in host:
                return str(ip_address(host))
        except ValueError:
            pass
        if (
            len(host) > 253
            or re.fullmatch(r"[0-9.]+", host)
            or not all(
                re.fullmatch(r"[a-zA-Z0-9](?:[a-zA-Z0-9-]{0,61}[a-zA-Z0-9])?", label)
                for label in host.split(".")
            )
        ):
            raise ValueError("API_HOST 无效")
        return host


class AppConfig(BaseModel, frozen=True, strict=True, extra="forbid", hide_input_in_errors=True):
    """服务启动前完成校验的配置，运行期间不再重读文件。"""

    agent: AgentConfig
    llm: LLMSettings = Field(repr=False)
    tools: ToolSettings
    api: APISettings


def load_config() -> AppConfig:
    """各读取一次当前目录的 .env 和 tools.toml，在任何网络连接前拒绝错误配置。"""
    values = read_dotenv()
    agent = parse_agent_config(values)
    llm = parse_llm_settings(values, max_retries=agent.max_retries)
    port = values.get("API_PORT", "8000") or ""
    try:
        api = APISettings(
            host=values.get("API_HOST", "127.0.0.1") or "",
            port=int(port) if port.isdecimal() and len(port) <= 5 else 0,
        )
    except ValidationError as exc:
        names = ["API_" + str(error["loc"][0]).upper() for error in exc.errors(include_input=False)]
        raise LLMConfigurationError("请检查配置：" + "、".join(names)) from None
    return AppConfig(agent=agent, llm=llm, tools=load_tool_settings(), api=api)


__all__ = [
    "APISettings",
    "AgentConfig",
    "AppConfig",
    "LLMSettings",
    "ToolConfigurationError",
    "ToolSettings",
    "load_config",
]
