"""按需读取当前工作目录的内置工具和 MCP 服务配置。"""

import re
import tomllib
from pathlib import Path
from urllib.parse import urlsplit

from pydantic import BaseModel, Field, ValidationError

from microsre.tools.base import DEFAULT_MAX_CONCURRENCY, validate_tool_name


class ToolConfigurationError(ValueError):
    """工具配置无法读取、结构非法或名称不可用。"""


class MCPServerSettings(BaseModel, extra="forbid", strict=True, hide_input_in_errors=True):
    """默认关闭远端服务，白名单保留用户确认只读的原始工具名称。"""

    enabled: bool = False
    url: str = Field(default="", repr=False)
    allowed_tools: list[str] = Field(default_factory=list)


class _ToolsTable(BaseModel, extra="forbid", strict=True, hide_input_in_errors=True):
    """[tools] 下的内置工具清单和所有工具共用的并发上限。"""

    builtin: list[str] | None = None
    max_concurrency: int = Field(default=DEFAULT_MAX_CONCURRENCY, ge=1)


class ToolSettings(_ToolsTable):
    """提供按声明顺序加载的内置工具和 MCP 服务。"""

    mcp_servers: dict[str, MCPServerSettings] = Field(default_factory=dict)


class _ToolsFile(BaseModel, extra="forbid", strict=True):
    """区分两个顶层表，避免拼写或嵌套错误导致意外启用工具。"""

    tools: _ToolsTable = Field(default_factory=_ToolsTable)
    mcp_servers: dict[str, MCPServerSettings] = Field(default_factory=dict)


def _validate_server_url(url: str) -> None:
    """只接受完整的 HTTP(S) 地址，禁止把凭据、查询串或片段写入端点。"""
    try:
        parts = urlsplit(url)
        if (
            parts.scheme not in {"http", "https"}
            or not parts.hostname
            or parts.port == 0
            or parts.username is not None
            or not url.isprintable()
            or re.search(r"[\s\\?#]", url)
        ):
            raise ValueError
    except ValueError:
        raise ToolConfigurationError(
            "tools.toml 的 mcp_servers 服务 url 须为无凭据、查询串或片段的 HTTP(S) 地址。"
        ) from None


def _validate_server(name: str, server: MCPServerSettings) -> None:
    """检查单个服务及原始工具名，拼接后的名称也须满足模型接口的长度限制。"""
    try:
        validate_tool_name(name)
    except ValueError:
        raise ToolConfigurationError(
            "tools.toml 的 mcp_servers 服务名须为 1 至 64 位英文字母、数字、下划线或短横线。"
        ) from None
    if server.enabled or server.url:
        _validate_server_url(server.url)
    if server.enabled and not server.allowed_tools:
        raise ToolConfigurationError("tools.toml 启用 MCP 服务时必须设置非空的 allowed_tools。")
    if len(set(server.allowed_tools)) != len(server.allowed_tools):
        raise ToolConfigurationError("tools.toml 的 MCP allowed_tools 中工具名称重复。")
    try:
        for tool_name in server.allowed_tools:
            validate_tool_name(tool_name)
            validate_tool_name(f"{name}__{tool_name}")
    except ValueError:
        raise ToolConfigurationError(
            "tools.toml 的 MCP allowed_tools 须填写原始工具名，仅限英文字母、数字、"
            "下划线或短横线，拼接服务名和双下划线后不得超过 64 个字符。"
        ) from None


def load_tool_settings() -> ToolSettings:
    """只在文件缺失时使用默认值，损坏或无法读取的配置必须报错。"""
    try:
        content = Path("tools.toml").read_text(encoding="utf-8-sig")
    except FileNotFoundError:
        return ToolSettings()
    except (OSError, UnicodeError):
        raise ToolConfigurationError("无法读取 tools.toml，请检查文件权限和 UTF-8 编码。") from None

    try:
        settings = _ToolsFile.model_validate(tomllib.loads(content))
    except tomllib.TOMLDecodeError:
        raise ToolConfigurationError("tools.toml 的 TOML 语法错误，请检查重复定义。") from None
    except ValidationError as exc:
        # 错误路径中可能含有用户输入的表名，不能直接转发校验异常。
        location = exc.errors(include_input=False)[0]["loc"]
        if location == ("tools", "max_concurrency"):
            raise ToolConfigurationError(
                "tools.toml 的 tools.max_concurrency 必须是正整数。"
            ) from None
        if location[0] == "mcp_servers":
            raise ToolConfigurationError(
                "tools.toml 的 mcp_servers 须按服务名分表，仅支持布尔值 enabled、"
                "字符串 url 和字符串数组 allowed_tools。"
            ) from None
        raise ToolConfigurationError(
            "tools.toml 仅支持 [tools] 和 [mcp_servers.服务名]。"
            "请检查 tools.builtin 字符串数组和 tools.max_concurrency 正整数。"
        ) from None

    seen: set[str] = set()
    for name in settings.tools.builtin or ():
        if not name.strip():
            raise ToolConfigurationError("tools.toml 的 tools.builtin 中工具名称不能为空。")
        if name in seen:
            raise ToolConfigurationError("tools.toml 的 tools.builtin 中工具名称重复。")
        seen.add(name)
    for name, server in settings.mcp_servers.items():
        _validate_server(name, server)
    return ToolSettings(
        builtin=settings.tools.builtin,
        max_concurrency=settings.tools.max_concurrency,
        mcp_servers=settings.mcp_servers,
    )
