"""Agent 轮数配置。"""

from microsre.config.loader import read_dotenv
from microsre.llm.exceptions import LLMConfigurationError


def resolve_max_steps(cli_value: int | None = None) -> int:
    """优先使用命令行轮数，其次读取 .env，未设置时默认 10 轮。"""
    steps = cli_value
    if steps is None:
        try:
            value = (read_dotenv().get("AGENT_MAX_STEPS", "10") or "").strip()
            steps = int(value) if value.isdecimal() else None
        except (OSError, ValueError):
            raise LLMConfigurationError("无法读取 AGENT_MAX_STEPS，请检查 .env 文件") from None

    if type(steps) is not int or steps < 1:
        raise LLMConfigurationError("AGENT_MAX_STEPS 必须是正整数")
    return steps
