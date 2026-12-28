"""从当前工作目录的 tools.toml 读取系统工具和数据源配置。"""

import re
import tomllib
from pathlib import Path
from typing import Self
from urllib.parse import urlsplit

import httpx
from pydantic import BaseModel, Field, ValidationError, model_validator

from microsre.tools.base import DEFAULT_MAX_CONCURRENCY, validate_tool_name
from microsre.tools.builtin import builtin_factories


class ToolConfigurationError(ValueError):
    """工具配置无法读取、结构非法或名称不可用。"""


class _HTTPSourceSettings(BaseModel, extra="forbid", strict=True, hide_input_in_errors=True):
    """只读 HTTP 数据源共用启用开关和地址约束。"""

    enabled: bool = False
    url: str = Field(default="", repr=False)

    @model_validator(mode="after")
    def validate_endpoint(self) -> Self:
        """允许省略未启用的端点，提供地址时仍须符合只读客户端的约束。"""
        if self.enabled or self.url:
            address = _validate_server_url(self.url)
            # 拒绝主机名中经过编码的分隔符，保留代理路径中的合法百分号编码。
            if "%" in address.host:
                raise ValueError("数据源主机名不能包含百分号编码")
        return self


class PrometheusSettings(_HTTPSourceSettings):
    """Prometheus 指标发现和 PromQL 查询共用的端点。"""


class LokiSettings(_HTTPSourceSettings):
    """Loki 日志与聚合查询使用的端点。"""


class TempoSettings(_HTTPSourceSettings):
    """TraceQL 搜索与按标识获取调用链共用的 Tempo 端点。"""


def validate_docker_project(value: str) -> str:
    """校验 Compose 项目名，不对名称做可能改变项目归属的转换。"""
    if not isinstance(value, str) or not re.fullmatch(r"[a-z0-9][a-z0-9_-]*", value):
        raise ValueError("Compose 项目名无效")
    return value


class DockerSettings(BaseModel, extra="forbid", strict=True, hide_input_in_errors=True):
    """仅允许本地配置指定一个 Compose 项目，默认关闭容器诊断。"""

    enabled: bool = False
    project: str = Field(default="", repr=False)

    @model_validator(mode="after")
    def validate_project(self) -> Self:
        """启用时必须提供项目名；关闭时允许省略，但拒绝显式传入的非法名称。"""
        if self.enabled or "project" in self.model_fields_set:
            validate_docker_project(self.project)
        return self


class MCPServerSettings(BaseModel, extra="forbid", strict=True, hide_input_in_errors=True):
    """默认关闭远端服务，白名单保留用户确认只读的原始工具名称。"""

    enabled: bool = False
    url: str = Field(default="", repr=False)
    allowed_tools: list[str] = Field(default_factory=list)


class _ToolsTable(BaseModel, extra="forbid", strict=True, hide_input_in_errors=True):
    """[tools] 下的系统工具清单及并发上限。"""

    builtin: list[str] | None = None
    max_concurrency: int = Field(default=DEFAULT_MAX_CONCURRENCY, ge=1)


class ToolSettings(_ToolsTable):
    """提供系统工具选择、独立数据源和按声明顺序加载的 MCP 服务。"""

    prometheus: PrometheusSettings = Field(default_factory=PrometheusSettings)
    loki: LokiSettings = Field(default_factory=LokiSettings)
    tempo: TempoSettings = Field(default_factory=TempoSettings)
    docker: DockerSettings = Field(default_factory=DockerSettings)
    mcp_servers: dict[str, MCPServerSettings] = Field(default_factory=dict)


class _ToolsFile(BaseModel, extra="forbid", strict=True, hide_input_in_errors=True):
    """区分各顶层表，避免拼写或嵌套错误导致意外启用工具。"""

    tools: _ToolsTable = Field(default_factory=_ToolsTable)
    prometheus: PrometheusSettings = Field(default_factory=PrometheusSettings)
    loki: LokiSettings = Field(default_factory=LokiSettings)
    tempo: TempoSettings = Field(default_factory=TempoSettings)
    docker: DockerSettings = Field(default_factory=DockerSettings)
    mcp_servers: dict[str, MCPServerSettings] = Field(default_factory=dict)


def _validate_server_url(url: str) -> httpx.URL:
    """只接受完整的 HTTP(S) 地址，禁止把凭据、查询串或片段写入端点。"""
    try:
        parts = urlsplit(url)
        if (
            parts.scheme not in {"http", "https"}
            or not parts.hostname
            or parts.port == 0
            or parts.netloc.endswith(":")
            or parts.username is not None
            or not url.isprintable()
            or re.search(r"[\s\\?#]", url)
        ):
            raise ValueError
        # 同时确认实际使用的 HTTP 客户端能解析主机名和端口，不发起连接。
        return httpx.URL(url)
    except (ValueError, httpx.InvalidURL):
        raise ToolConfigurationError(
            "tools.toml 的服务 url 须为无凭据、查询串或片段的 HTTP(S) 地址。"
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
        if location[0] in ("prometheus", "loki", "tempo"):
            raise ToolConfigurationError(
                f"tools.toml 的 [{location[0]}] 仅支持布尔值 enabled 和字符串 url。"
                "启用时须填写不含凭据、查询串或片段的 HTTP(S) 地址。"
            ) from None
        if location[0] == "docker":
            raise ToolConfigurationError(
                "tools.toml 的 [docker] 仅支持布尔值 enabled 和字符串 project。"
                "启用时须填写 Compose 项目名，以小写字母或数字开头，"
                "仅含小写字母、数字、下划线和短横线。"
            ) from None
        if location[0] == "mcp_servers":
            raise ToolConfigurationError(
                "tools.toml 的 mcp_servers 须按服务名分表，仅支持布尔值 enabled、"
                "字符串 url 和字符串数组 allowed_tools。"
            ) from None
        raise ToolConfigurationError(
            "tools.toml 仅支持 [tools]、[prometheus]、[loki]、[tempo]、[docker] "
            "和 [mcp_servers.服务名]。"
            "请检查 tools.builtin 字符串数组和 tools.max_concurrency 正整数。"
        ) from None

    seen: set[str] = set()
    for name in settings.tools.builtin or ():
        if not name.strip():
            raise ToolConfigurationError("tools.toml 的 tools.builtin 中工具名称不能为空。")
        if name in seen:
            raise ToolConfigurationError("tools.toml 的 tools.builtin 中工具名称重复。")
        seen.add(name)
    factories = builtin_factories()
    for name in seen:
        if name not in factories:
            # 仅回显普通内置名称的拼写，避免输出误填的地址或凭据。
            hint = f" {name!r}" if re.fullmatch(r"[a-z][a-z_]{0,31}", name) else ""
            raise ToolConfigurationError(
                f"tools.toml 的 tools.builtin 包含未知工具{hint}。"
                f"可选工具有 {'、'.join(factories)}。"
            )
    for name, server in settings.mcp_servers.items():
        _validate_server(name, server)
    return ToolSettings(
        builtin=settings.tools.builtin,
        max_concurrency=settings.tools.max_concurrency,
        prometheus=settings.prometheus,
        loki=settings.loki,
        tempo=settings.tempo,
        docker=settings.docker,
        mcp_servers=settings.mcp_servers,
    )
