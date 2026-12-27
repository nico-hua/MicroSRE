"""根据当前目录的配置装配工具，按命令管理远端连接。"""

import re
from collections.abc import Callable, Iterator
from contextlib import ExitStack, contextmanager

from microsre.config.tools import MCPServerSettings, ToolConfigurationError, load_tool_settings
from microsre.tools.base import Tool
from microsre.tools.builtin import builtin_factories
from microsre.tools.docker.client import DockerClient
from microsre.tools.docker.tools import GetContainerEvents, GetContainers
from microsre.tools.loki.client import LokiClient
from microsre.tools.loki.tools import QueryLoki
from microsre.tools.mcp.adapter import MCPTool
from microsre.tools.mcp.client import MCPClient, mcp_connections
from microsre.tools.prometheus.client import PrometheusClient
from microsre.tools.prometheus.tools import ListMetrics, QueryPrometheus
from microsre.tools.registry import ToolRegistry
from microsre.tools.tempo.client import TempoClient
from microsre.tools.tempo.tools import GetTrace, SearchTraces


class ToolLoadError(RuntimeError):
    """已启用的工具来源无法连接、发现或安全注册。"""


def _builtins(selected: list[str] | None) -> Iterator[Tool]:
    """先检查全部名称，再按配置顺序构造选中的内置工具。"""
    factories = builtin_factories()
    names = list(factories) if selected is None else selected
    for name in names:
        if name not in factories:
            # 仅回显普通内置名称的拼写，避免输出误填的地址或凭据。
            hint = f" {name!r}" if re.fullmatch(r"[a-z][a-z_]{0,31}", name) else ""
            raise ToolConfigurationError(
                f"tools.toml 的 tools.builtin 包含未知工具{hint}。"
                f"可选工具有 {'、'.join(factories)}。"
            )
    for name in names:
        yield factories[name]()


def _register_server(
    registry: ToolRegistry,
    server: str,
    settings: MCPServerSettings,
    connect: Callable[[str], MCPClient],
) -> None:
    """一次发现，按本地白名单顺序精确匹配原名，不受远端列表顺序影响。"""
    try:
        client = connect(settings.url)
        definitions = client.list_tools()
    except Exception:
        # SDK 异常可能含 URL、HTTP 正文或服务端消息，不转发给终端。
        raise ToolLoadError(
            f"MCP 服务 {server} 初始化或工具发现失败，请检查地址和服务状态。"
        ) from None

    selected = {}
    for tool in definitions:
        if tool.name not in settings.allowed_tools:
            continue
        if tool.name in selected:
            raise ToolLoadError(f"MCP 服务 {server} 返回重复的白名单工具名。")
        hints = tool.annotations
        if hints and (hints.readOnlyHint is False or hints.destructiveHint is True):
            raise ToolLoadError(f"MCP 服务 {server} 的工具 {tool.name} 与只读要求冲突。")
        selected[tool.name] = tool

    for name in settings.allowed_tools:
        if name not in selected:
            raise ToolLoadError(f"MCP 服务 {server} 未提供白名单工具 {name}。")
        if registry.get(f"{server}__{name}") is not None:
            raise ToolLoadError(f"MCP 服务 {server} 的工具 {name} 注册名称冲突。")
        try:
            registry.register(MCPTool(server, selected[name], client))
        except Exception:
            raise ToolLoadError(
                f"MCP 服务 {server} 的工具 {name} 定义或参数 Schema 无效。"
            ) from None


@contextmanager
def load_tool_registry() -> Iterator[ToolRegistry]:
    """全部工具成功装配后才交给命令，未启用 MCP 时无需启动事件循环。"""
    settings = load_tool_settings()
    registry = ToolRegistry(
        _builtins(settings.builtin),
        max_concurrency=settings.max_concurrency,
        evidence_enabled=settings.evidence_enabled,
    )
    with ExitStack() as stack:
        if settings.prometheus.enabled:
            try:
                client = stack.enter_context(PrometheusClient(settings.prometheus.url))
                registry.register(ListMetrics(client))
                registry.register(QueryPrometheus(client))
            except Exception:
                raise ToolLoadError("Prometheus 客户端或指标工具初始化失败。") from None

        if settings.loki.enabled:
            try:
                loki = stack.enter_context(LokiClient(settings.loki.url))
                registry.register(QueryLoki(loki))
            except Exception:
                raise ToolLoadError("Loki 客户端或日志工具初始化失败。") from None

        if settings.tempo.enabled:
            try:
                tempo = stack.enter_context(TempoClient(settings.tempo.url))
                registry.register(SearchTraces(tempo))
                registry.register(GetTrace(tempo))
            except Exception:
                raise ToolLoadError("Tempo 客户端或调用链工具初始化失败。") from None

        if settings.docker.enabled:
            # 只绑定本地项目名，Docker 端点和子进程均在执行查询时处理。
            try:
                docker = DockerClient(settings.docker.project)
                registry.register(GetContainers(docker))
                registry.register(GetContainerEvents(docker))
            except Exception:
                raise ToolLoadError("Docker 容器工具初始化失败。") from None

        enabled = [(name, cfg) for name, cfg in settings.mcp_servers.items() if cfg.enabled]
        if enabled:
            connect = stack.enter_context(mcp_connections())
            for name, config in enabled:
                _register_server(registry, name, config, connect)
        yield registry
