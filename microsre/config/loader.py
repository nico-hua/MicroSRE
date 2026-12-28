"""配置文件读取。"""

from dotenv import dotenv_values

from microsre.llm.exceptions import LLMConfigurationError


def read_dotenv() -> dict[str, str | None]:
    """按需读取当前目录的 .env，兼容 UTF-8 BOM，关闭可能读取系统变量的插值。"""
    try:
        return dotenv_values(".env", encoding="utf-8-sig", interpolate=False)
    except (OSError, UnicodeError):
        raise LLMConfigurationError("无法读取配置，请检查当前目录的 .env 文件") from None
