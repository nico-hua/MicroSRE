"""只在临时目录中读取 MCP 配置，不连接服务。"""

from pathlib import Path

import pytest

from microsre.config.tools import ToolConfigurationError, load_tool_settings


@pytest.fixture
def config_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """隔离当前目录，避免访问用户的工具配置。"""
    monkeypatch.chdir(tmp_path)
    return tmp_path / "tools.toml"


def test_mcp_defaults_and_example_are_disabled(config_file: Path) -> None:
    """缺少文件、未显式开启和使用仓库示例时都不启用远端工具。"""
    assert load_tool_settings().mcp_servers == {}
    config_file.write_text("[mcp_servers.staging]", encoding="utf-8")
    settings = load_tool_settings()
    assert settings.builtin is None
    server = settings.mcp_servers["staging"]
    assert not server.enabled and server.url == "" and server.allowed_tools == []

    example = Path(__file__).resolve().parents[1] / "tools.example.toml"
    config_file.write_bytes(example.read_bytes())
    servers = load_tool_settings().mcp_servers
    assert "example" in servers and not any(item.enabled for item in servers.values())
    assert servers["example"].allowed_tools == []


def test_mcp_preserves_order_and_independent_builtin_selection(config_file: Path) -> None:
    """关闭内置工具不影响独立服务，保留原始工具名、大小写和声明顺序。"""
    config_file.write_text(
        """[tools]
builtin = []
[mcp_servers.z_cluster]
enabled = true
url = "http://localhost:8001/mcp"
allowed_tools = ["list_pods", "get_pod_logs"]
[mcp_servers.a__cluster]
enabled = true
url = "https://example.invalid/mcp"
allowed_tools = ["read__Pods-1", "list_pods"]
""",
        encoding="utf-8-sig",
    )
    settings = load_tool_settings()
    assert settings.builtin == []
    assert list(settings.mcp_servers) == ["z_cluster", "a__cluster"]
    first, second = settings.mcp_servers.values()
    assert first.enabled and first.url == "http://localhost:8001/mcp"
    assert first.allowed_tools == ["list_pods", "get_pod_logs"]
    assert second.enabled and second.url == "https://example.invalid/mcp"
    assert second.allowed_tools == ["read__Pods-1", "list_pods"]


@pytest.mark.parametrize(
    "content",
    [
        "mcp_servers = false",
        "[tools.mcp_servers.bad]",
        "[mcp_servers]\ninvalid = 1",
        "[mcp_servers.cluster]\n[mcp_servers.cluster]",
        '[mcp_servers.cluster]\nenabled = "true"',
        "[mcp_servers.cluster]\nenable = true",
        '[mcp_servers.""]',
        '[mcp_servers."bad.server"]',
        '[mcp_servers."集群"]',
        '[mcp_servers."private marker"]',
        "[mcp_servers.cluster]\nenabled = true",
        '[mcp_servers.cluster]\nenabled = true\nallowed_tools = ["get_pod_logs"]',
        '[mcp_servers.cluster]\nenabled = true\nurl = "https://example.invalid/mcp"',
    ],
)
def test_invalid_mcp_structure_is_sanitized(config_file: Path, content: str) -> None:
    """拒绝错误表名、重复服务、非法名称和启用时缺少的字段。"""
    config_file.write_text(content, encoding="utf-8")
    with pytest.raises(ToolConfigurationError, match="tools.toml") as caught:
        load_tool_settings()
    assert "private marker" not in str(caught.value)
    assert "example.invalid" not in str(caught.value)


@pytest.mark.parametrize(
    "url",
    [
        "",
        "   ",
        "localhost:8001/mcp",
        "file:///private-marker",
        "http:///mcp",
        "https://bad host/mcp",
        "https://example.invalid:99999/mcp",
        "http://user:private-marker@example.invalid/mcp",
        "https://example.invalid/mcp?token=private-marker",
        "https://example.invalid/mcp#private-marker",
    ],
)
def test_invalid_mcp_url_does_not_expose_input(config_file: Path, url: str) -> None:
    """地址必须是有效的 HTTP(S) 服务地址，错误不回显凭据和端点。"""
    config_file.write_text(
        f'[mcp_servers.cluster]\nenabled = true\nurl = "{url}"\nallowed_tools = ["read"]',
        encoding="utf-8",
    )
    with pytest.raises(ToolConfigurationError, match="url") as caught:
        load_tool_settings()
    assert "private-marker" not in str(caught.value)
    assert "example.invalid" not in repr(caught.value)


@pytest.mark.parametrize(
    "selection",
    [
        "[]",
        '"list_pods"',
        "[true]",
        '[""]',
        '[" list_pods"]',
        '["*"]',
        '["list.*"]',
        '["查询"]',
        '["private-marker", "private-marker"]',
    ],
)
def test_mcp_allowlist_requires_exact_unique_names(config_file: Path, selection: str) -> None:
    """仅接受非空的精确名称数组，禁止通配符、重复名称和隐式修剪。"""
    config_file.write_text(
        '[mcp_servers.cluster]\nenabled = true\nurl = "http://localhost:8001/mcp"\n'
        f"allowed_tools = {selection}",
        encoding="utf-8",
    )
    with pytest.raises(ToolConfigurationError, match="allowed_tools") as caught:
        load_tool_settings()
    assert "private-marker" not in str(caught.value)


def test_combined_name_length_includes_separator(config_file: Path) -> None:
    """模型可见名称包含服务名和两个下划线，恰好 64 个字符时仍然合法。"""
    prefix = '[mcp_servers.a]\nenabled = true\nurl = "https://example.invalid/mcp"\n'
    name = "x" * 61
    config_file.write_text(prefix + f'allowed_tools = ["{name}"]', encoding="utf-8")
    assert load_tool_settings().mcp_servers["a"].allowed_tools == [name]
    config_file.write_text(prefix + f'allowed_tools = ["{name}x"]', encoding="utf-8")
    with pytest.raises(ToolConfigurationError, match="64"):
        load_tool_settings()
