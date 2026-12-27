"""模型、Agent 轮数和工具配置的公共接口。"""

from microsre.config.agent import resolve_max_steps
from microsre.config.llm import LLMSettings, load_llm_settings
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
CONFIG_KEYS = ("AGENT_MAX_STEPS", *(f"LLM_{name.upper()}" for name in LLMSettings.model_fields))

__all__ = [
    "CONFIG_KEYS",
    "DockerSettings",
    "LLMSettings",
    "LokiSettings",
    "MCPServerSettings",
    "PrometheusSettings",
    "TempoSettings",
    "ToolConfigurationError",
    "ToolSettings",
    "load_llm_settings",
    "load_tool_settings",
    "resolve_max_steps",
]
