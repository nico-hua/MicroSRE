"""按需读取当前工作目录的内置工具配置。"""

import tomllib
from pathlib import Path

from pydantic import BaseModel, Field, ValidationError


class ToolConfigurationError(ValueError):
    """工具配置无法读取、结构非法或名称不可用。"""


class ToolSettings(BaseModel, extra="forbid", strict=True):
    """未指定 builtin 时使用默认清单，空数组表示显式禁用。"""

    builtin: list[str] | None = None


class _ToolsFile(BaseModel, extra="forbid", strict=True):
    """校验顶层表名，防止拼写错误导致意外启用全部工具。"""

    tools: ToolSettings = Field(default_factory=ToolSettings)


def load_tool_settings() -> ToolSettings:
    """只在文件缺失时使用默认值，损坏或无法读取的配置必须报错。"""
    try:
        content = Path("tools.toml").read_text(encoding="utf-8-sig")
    except FileNotFoundError:
        return ToolSettings()
    except (OSError, UnicodeError):
        raise ToolConfigurationError("无法读取 tools.toml，请检查文件权限和 UTF-8 编码。") from None

    try:
        settings = _ToolsFile.model_validate(tomllib.loads(content)).tools
    except tomllib.TOMLDecodeError:
        raise ToolConfigurationError("tools.toml 的 TOML 语法错误。") from None
    except ValidationError:
        raise ToolConfigurationError(
            "tools.toml 仅支持 [tools] 表下的 builtin 字段，值须为工具名称字符串数组。"
        ) from None

    seen: set[str] = set()
    for name in settings.builtin or ():
        if not name.strip():
            raise ToolConfigurationError("tools.toml 的 tools.builtin 中工具名称不能为空。")
        if name in seen:
            raise ToolConfigurationError(f"tools.toml 的 tools.builtin 中工具名称重复 {name!r}。")
        seen.add(name)
    return settings
