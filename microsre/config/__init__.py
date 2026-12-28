"""模型、Agent 运行参数和工具配置的公共接口。"""

from microsre.config.agent import (
    AGENT_CONFIG_KEYS,
    AgentConfig,
    load_agent_config,
    parse_agent_config,
    resolve_max_steps,
)
from microsre.config.llm import LLM_CONFIG_KEYS, LLMSettings, load_llm_settings, parse_llm_settings
from microsre.config.loader import read_dotenv
from microsre.config.tools import (
    DockerSettings,
    LokiSettings,
    MCPServerSettings,
    PrometheusSettings,
    TempoSettings,
    ToolConfigurationError,
    ToolSettings,
    load_tool_settings,
)

# CLI 只展示已知配置名，避免把异常原文中的配置值写入终端。
CONFIG_KEYS = (*LLM_CONFIG_KEYS, *AGENT_CONFIG_KEYS)


def load_run_settings(max_steps: int | None = None) -> tuple[LLMSettings, AgentConfig]:
    """从同一份 .env 快照构造客户端配置与不含凭据的 Agent 运行配置。"""
    values = read_dotenv()
    config = parse_agent_config(values, max_steps)
    return parse_llm_settings(values, max_retries=config.max_retries), config


__all__ = [
    "CONFIG_KEYS",
    "AgentConfig",
    "DockerSettings",
    "LLMSettings",
    "LokiSettings",
    "MCPServerSettings",
    "PrometheusSettings",
    "TempoSettings",
    "ToolConfigurationError",
    "ToolSettings",
    "load_agent_config",
    "load_llm_settings",
    "load_run_settings",
    "load_tool_settings",
    "resolve_max_steps",
]
