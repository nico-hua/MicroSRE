"""在独立工作目录验证 Prometheus 配置、注册顺序和命令级连接池。"""

from pathlib import Path
from typing import Any
from unittest.mock import patch

import httpx
import pytest
from mcp import types
from typer.testing import CliRunner

from microsre.agent.messages import ToolCall
from microsre.agent.stats import ExecutionStats
from microsre.cli import app
from microsre.config.tools import ToolConfigurationError, load_tool_settings
from microsre.tools.loader import ToolLoadError, load_tool_registry

PROMETHEUS = """
[prometheus]
enabled = true
url = "https://metrics.invalid/prom"
"""
MCP = """
[mcp_servers.cluster]
enabled = true
url = "https://cluster.invalid/mcp"
allowed_tools = ["pods"]
"""


@pytest.fixture
def config_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """禁止读取用户的配置，所有文件只写入测试临时目录。"""
    monkeypatch.chdir(tmp_path)
    return tmp_path / "tools.toml"


@pytest.mark.parametrize(
    "content",
    [
        None,
        "[prometheus]",
        '[prometheus]\nurl = "http://localhost"',
        "[prometheus]\nenabled = false",
    ],
)
def test_disabled_by_default(config_file: Path, content: str | None) -> None:
    """只有显式启用才创建客户端，单独填写地址也不会启用。"""
    if content is not None:
        config_file.write_text(content, encoding="utf-8")
    assert not load_tool_settings().prometheus.enabled
    with (
        patch("microsre.tools.loader.PrometheusClient", side_effect=AssertionError),
        load_tool_registry() as registry,
    ):
        assert registry.list_names() == ["get_current_time"]


def test_environment_is_ignored(config_file: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """系统变量与 .env 均不能启用数据源或补齐 tools.toml 缺少的地址。"""
    monkeypatch.setenv("PROMETHEUS_ENABLED", "true")
    monkeypatch.setenv("PROMETHEUS_URL", "https://unwanted.invalid")
    Path(".env").write_text("PROMETHEUS_URL=https://unwanted.invalid\n", encoding="utf-8")
    assert not load_tool_settings().prometheus.enabled
    config_file.write_text("[prometheus]\nenabled = true", encoding="utf-8")
    with pytest.raises(ToolConfigurationError):
        load_tool_settings()
    config_file.write_text(PROMETHEUS, encoding="utf-8")
    settings = load_tool_settings()
    assert settings.prometheus.url == "https://metrics.invalid/prom"
    assert "metrics.invalid" not in repr(settings)


@pytest.mark.parametrize(
    "content",
    [
        "prometheus = true",
        "[tools.prometheus]",
        "[prometheus]\nenabled = 1",
        '[prometheus]\nenabled = "false"',
        "[prometheus]\nurl = 9090",
        "[prometheus]\ntimeout_seconds = 3",
        "[prometheus]\nenabled = false\nurl = 'file:///invalid'",
        "[tools]\nbuiltin = ['list_metrics']",
    ],
)
def test_invalid_group_rejected_before_loading(config_file: Path, content: str) -> None:
    """只支持独立顶层配置，系统工具清单不能直接启用指标发现。"""
    config_file.write_text(content, encoding="utf-8")
    with (
        patch("microsre.tools.loader.PrometheusClient", side_effect=AssertionError),
        pytest.raises(ToolConfigurationError, match="tools.toml"),
        load_tool_registry(),
    ):
        pytest.fail("无效配置不应产生注册器")


@pytest.mark.parametrize(
    "url",
    [
        "",
        "localhost:9090",
        "file:///private-marker",
        "http:///missing-host",
        "http://invalid host",
        "http://bad%20host",
        "http://user%40metrics.invalid",
        "https://metrics.invalid:",
        "https://256.256.256.256",
        "http://localhost:0",
        "http://localhost:",
        "http://localhost:65536",
        "https://user:private-marker@metrics.invalid",
        "https://@metrics.invalid",
        "https://metrics.invalid/?key=private-marker",
        "http://metrics.invalid#private-marker",
        "https://metrics.invalid?",
        "https://metrics.invalid#",
    ],
)
def test_unsafe_url_is_redacted(config_file: Path, url: str) -> None:
    """CLI 拒绝无效地址，不泄露凭据或完整端点。"""
    config_file.write_text(f'[prometheus]\nenabled = true\nurl = "{url}"', encoding="utf-8")
    with patch("microsre.tools.loader.PrometheusClient", side_effect=AssertionError):
        result = CliRunner().invoke(app, ["tools", "list"])
    assert result.exit_code == 2
    assert "prometheus" in result.stderr.lower() and "url" in result.stderr.lower()
    assert "private-marker" not in result.output and "metrics.invalid" not in result.output


@pytest.fixture
def clients(monkeypatch: pytest.MonkeyPatch) -> list[httpx.Client]:
    """只替换传输层，记录真实 HTTPX 客户端的打开与关闭状态。"""
    opened: list[httpx.Client] = []
    client = httpx.Client

    def reply(request: httpx.Request) -> httpx.Response:
        """保留配置中的路径前缀，防止向错误的服务路径请求指标。"""
        assert request.url.host == "metrics.invalid"
        assert request.url.path == "/prom/api/v1/label/__name__/values"
        return httpx.Response(200, json={"status": "success", "data": ["up"]})

    def create(**options: Any) -> httpx.Client:
        """同一命令中出现重复构造或未释放连接时可在测试结束前发现。"""
        options["transport"] = httpx.MockTransport(reply)
        opened.append(client(**options))
        return opened[-1]

    monkeypatch.setattr(httpx, "Client", create)
    return opened


def test_list_closes_without_probing(config_file: Path, clients: list[httpx.Client]) -> None:
    """列出指标工具后关闭连接池，不能发送任何 HTTP 请求或向终端输出端点。"""
    config_file.write_text(PROMETHEUS, encoding="utf-8-sig")
    with patch.object(httpx.MockTransport, "handle_request", side_effect=AssertionError) as send:
        result = CliRunner().invoke(app, ["tools", "list"])
    send.assert_not_called()
    assert result.exit_code == 0 and "metrics.invalid" not in result.output
    assert len(clients) == 1 and clients[0].is_closed


def test_clients_are_scoped_to_loading(config_file: Path, clients: list[httpx.Client]) -> None:
    """同次加载中的多次执行共享连接池，下次加载重新建立。"""
    config_file.write_text(PROMETHEUS, encoding="utf-8")
    for count in (1, 2):
        with load_tool_registry() as registry:
            for index in range(2):
                call = ToolCall(tool_call_id=str(index), name="list_metrics")
                result = registry.for_run(ExecutionStats()).execute(call)
                assert result.status == "success"
                assert isinstance(result.result, dict) and result.result["metrics"] == ["up"]
            assert len(clients) == count and not clients[-1].is_closed
            assert not clients[-1].trust_env and not clients[-1].follow_redirects
        assert clients[-1].is_closed


@pytest.mark.parametrize("error", [RuntimeError, KeyboardInterrupt])
def test_mixed_tools_release_on_abort(
    config_file: Path, clients: list[httpx.Client], error: type[BaseException]
) -> None:
    """注册顺序不依赖表的书写顺序，使用中异常和中断都释放连接。"""
    config_file.write_text(MCP + PROMETHEUS + "[tools]\nmax_concurrency = 2", encoding="utf-8")
    with patch("microsre.tools.loader.mcp_connections") as connections:
        connect = connections.return_value.__enter__.return_value
        connect.return_value.list_tools.return_value = [
            types.Tool(name="pods", inputSchema={"type": "object"})
        ]
        with pytest.raises(error), load_tool_registry() as registry:
            assert registry.list_names() == ["get_current_time", "list_metrics", "cluster__pods"]
            assert registry.max_concurrency == 2
            assert len(clients) == 1 and not clients[0].is_closed
            raise error
        connections.return_value.__exit__.assert_called_once()
    assert clients[0].is_closed


def test_discovery_failure_closes_pool(config_file: Path, clients: list[httpx.Client]) -> None:
    """后续 MCP 服务装配失败时也要回收已经创建的 Prometheus 客户端。"""
    config_file.write_text(PROMETHEUS + MCP, encoding="utf-8")
    with patch("microsre.tools.loader.mcp_connections") as connections:
        connect = connections.return_value.__enter__.return_value
        connect.return_value.list_tools.side_effect = OSError
        with pytest.raises(ToolLoadError), load_tool_registry():
            pytest.fail("发现失败后不能交付部分工具")
        connections.return_value.__exit__.assert_called_once()
    assert len(clients) == 1 and clients[0].is_closed


def test_registration_failure_is_safe(config_file: Path, clients: list[httpx.Client]) -> None:
    """指标工具无法注册时释放连接池，不回显内部异常或继续连接 MCP 服务。"""
    config_file.write_text(PROMETHEUS + MCP, encoding="utf-8")
    with (
        patch("microsre.tools.loader.ListMetrics", side_effect=ValueError("private-marker")),
        patch("microsre.tools.loader.mcp_connections", side_effect=AssertionError),
    ):
        result = CliRunner().invoke(app, ["tools", "list"])
    assert result.exit_code == 1 and "Prometheus" in result.stderr
    assert "private-marker" not in result.output and "metrics.invalid" not in result.output
    assert len(clients) == 1 and clients[0].is_closed
