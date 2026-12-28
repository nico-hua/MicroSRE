"""从隔离的工作目录验证工具配置、按需构造、注册顺序和并发上限。"""

from pathlib import Path
from unittest.mock import patch

import pytest
from mcp import types

from microsre.agent.messages import ToolCall
from microsre.config.tools import ToolConfigurationError, load_tool_settings
from microsre.tools.builtin.current_time import GetCurrentTime
from microsre.tools.loader import load_tool_registry
from tests.fakes import BUILTIN_NAMES, FakeTool


@pytest.fixture
def config_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """每次在新的临时目录中加载，防止读取用户自己的配置。"""
    monkeypatch.chdir(tmp_path)
    return tmp_path / "tools.toml"


@pytest.mark.parametrize("content", [None, "", "[tools]", "# comment\n[tools]"])
def test_missing_selection_registers_all_tools(config_file: Path, content: str | None) -> None:
    """文件或字段缺失时按清单顺序加载。"""
    if content is not None:
        config_file.write_text(content, encoding="utf-8-sig")
    settings = load_tool_settings()
    assert settings.builtin is None
    assert settings.max_concurrency == 4
    with load_tool_registry(load_tool_settings()) as registry:
        assert registry.evidence_store is None
        assert registry.max_concurrency == 4
        assert registry.list_names() == BUILTIN_NAMES
        assert [item["name"] for item in registry.get_definitions()] == BUILTIN_NAMES


def test_example_matches_default_registration(config_file: Path) -> None:
    """仓库示例可直接使用，覆盖当前默认清单。"""
    example = Path(__file__).resolve().parents[1] / "tools.example.toml"
    config_file.write_bytes(example.read_bytes())
    assert load_tool_settings().builtin == BUILTIN_NAMES
    with load_tool_registry(load_tool_settings()) as registry:
        assert registry.evidence_store is None
        assert registry.max_concurrency == 4
        assert registry.list_names() == BUILTIN_NAMES


@pytest.mark.parametrize("value", ["true", "false", '"private-marker"'])
def test_obsolete_tool_option_is_rejected(config_file: Path, value: str) -> None:
    """旧字段按未知配置处理，错误中只提示配置位置。"""
    config_file.write_text(f"[tools]\nevidence_enabled = {value}", encoding="utf-8")
    with pytest.raises(ToolConfigurationError, match="tools.toml") as caught:
        load_tool_settings()
    assert "private-marker" not in str(caught.value)


def test_reader_is_bound_only_to_one_investigation(config_file: Path) -> None:
    """仅复制普通注册项，每次派生调查都绑定独立的读取入口。"""
    config_file.write_text('[tools]\nbuiltin=["read_evidence"]', encoding="utf-8")
    with load_tool_registry(load_tool_settings()) as registry:
        assert registry.evidence_store is None
        first = registry.for_run()
        second = first.for_run()
        assert registry.list_names() == ["read_evidence"]
        assert first.list_names() == second.list_names() == ["read_evidence"]
        assert first.get("read_evidence") is not second.get("read_evidence")
        assert first.evidence_store is not None and second.evidence_store is not None
        assert first.evidence_store is not second.evidence_store


@pytest.mark.parametrize(("selection", "names"), [("", BUILTIN_NAMES), ("builtin = []", [])])
def test_serial_limit_does_not_change_selection(
    config_file: Path, selection: str, names: list[str]
) -> None:
    """设为串行不限制注册数量，未启用任何工具时仍保留配置。"""
    config_file.write_text(f"[tools]\nmax_concurrency = 1\n{selection}", encoding="utf-8")
    assert load_tool_settings().max_concurrency == 1
    with (
        patch("microsre.tools.loader.mcp_connections", side_effect=AssertionError),
        load_tool_registry(load_tool_settings()) as registry,
    ):
        assert registry.list_names() == names
        assert registry.max_concurrency == 1
        current = registry.for_run()
        assert current.max_concurrency == 1
        assert current.list_names() == names


def test_mcp_registry_inherits_concurrency_limit(config_file: Path) -> None:
    """关闭内置工具后，MCP 注册器和每次调查仍沿用配置的并发上限。"""
    config_file.write_text(
        "[tools]\nbuiltin = []\nmax_concurrency = 7\n"
        '[mcp_servers.cluster]\nenabled = true\nurl = "https://offline.invalid/mcp"\n'
        'allowed_tools = ["pods"]\n',
        encoding="utf-8",
    )
    with patch("microsre.tools.loader.mcp_connections") as connections:
        connect = connections.return_value.__enter__.return_value
        connect.return_value.list_tools.return_value = [
            types.Tool(name="pods", inputSchema={"type": "object"})
        ]
        with load_tool_registry(load_tool_settings()) as registry:
            assert registry.list_names() == ["cluster__pods"]
            assert registry.max_concurrency == 7
            assert registry.for_run().max_concurrency == 7


@pytest.mark.parametrize(
    "value", ["0", "-1", "true", "false", "1.0", '"4"', '"private-marker"', "[]"]
)
def test_invalid_concurrency_is_redacted_before_loading(config_file: Path, value: str) -> None:
    """非正整数和错类型配置须在工具初始化前报错，不能泄露文件内容。"""
    config_file.write_text(
        f"[tools]\nmax_concurrency = {value}\n"
        '[mcp_servers.cluster]\nenabled = true\nurl = "https://private.invalid/mcp"\n'
        'allowed_tools = ["pods"]\n',
        encoding="utf-8",
    )
    with (
        patch("microsre.tools.loader.builtin_factories", side_effect=AssertionError),
        patch("microsre.tools.loader.mcp_connections", side_effect=AssertionError),
        pytest.raises(ToolConfigurationError) as caught,
        load_tool_registry(load_tool_settings()),
    ):
        pytest.fail("非法并发上限不应生成注册器")
    message = str(caught.value)
    assert "tools.toml" in message and "max_concurrency" in message and "正整数" in message
    assert "private-marker" not in message and "private.invalid" not in message


def test_disabled_builtin_is_not_constructed(config_file: Path) -> None:
    """关闭全部内置工具后不初始化时钟工具，错误结果仍与原始调用正确配对。"""
    config_file.write_text("[tools]\nbuiltin = []", encoding="utf-8")
    with (
        patch.object(GetCurrentTime, "__init__", side_effect=AssertionError),
        load_tool_registry(load_tool_settings()) as registry,
    ):
        assert registry.list_names() == []
        denied = registry.execute(ToolCall(tool_call_id="off", name="get_current_time"))
        assert denied.error_code == "unknown_tool" and denied.tool_call_id == "off"


def test_selection_is_ordered_lazy_and_isolated(config_file: Path) -> None:
    """用额外测试工厂验证按配置顺序装配，禁用的工具不构造，两次加载不共享实例。"""
    config_file.write_text('[tools]\nbuiltin = ["fake_b", "fake_a"]', encoding="utf-8")
    factories = {
        "get_current_time": GetCurrentTime,
        "fake_a": lambda: FakeTool({}, name="fake_a"),
        "fake_b": lambda: FakeTool({}, name="fake_b"),
    }
    with (
        patch("microsre.config.tools.builtin_factories", return_value=factories),
        patch("microsre.tools.loader.builtin_factories", return_value=factories),
        patch.object(GetCurrentTime, "__init__", side_effect=AssertionError),
        load_tool_registry(load_tool_settings()) as registry,
    ):
        assert registry.list_names() == ["fake_b", "fake_a"]
        assert registry.get("get_current_time") is None
        item = registry.get("fake_b")
        assert item and isinstance(item.tool, FakeTool)
        with load_tool_registry(load_tool_settings()) as second:
            other = second.get("fake_b")
        assert other and other.tool is not item.tool


@pytest.mark.parametrize(
    ("content", "hint"),
    [
        ("[tools", "TOML"),
        ("builtin = []", "tools"),
        ("[tools]\nbuiltins = []", "builtin"),
        ("[other]\nbuiltin = []", "tools"),
        ("tools = false", "tools"),
        ('[tools]\nbuiltin = "get_current_time"', "builtin"),
        ('[tools]\nbuiltin = ["get_current_time", 4]', "builtin"),
        ("[tools]\nbuiltin = [true]", "builtin"),
        ('[tools]\nbuiltin = ["  "]', "builtin"),
        ('[tools]\nbuiltin = ["get_current_time", "unavailable"]', "unavailable"),
        ('[tools]\nbuiltin = ["get_current_time", "get_current_time"]', "重复"),
    ],
)
def test_invalid_selection_fails_before_creating_tools(
    config_file: Path, content: str, hint: str
) -> None:
    """拼写、类型和名称错误必须在调用任何已选工厂之前暴露。"""
    config_file.write_text(content, encoding="utf-8")
    with patch.object(GetCurrentTime, "__init__", side_effect=AssertionError):
        with (
            pytest.raises(ToolConfigurationError) as error,
            load_tool_registry(load_tool_settings()),
        ):
            pytest.fail("非法配置不应生成注册器")
    assert "tools.toml" in str(error.value) and hint in str(error.value)


@pytest.mark.parametrize("removed", ["query_logs", "query_metrics", "get_service_status"])
def test_removed_tool_requires_config_change(config_file: Path, removed: str) -> None:
    """旧工具名称须明确报错，不能静默忽略、自动映射或只加载部分工具。"""
    config_file.write_text(
        f'[tools]\nbuiltin = ["get_current_time", "{removed}"]', encoding="utf-8"
    )
    with pytest.raises(ToolConfigurationError) as caught, load_tool_registry(load_tool_settings()):
        pytest.fail("已移除工具的配置不应被接受")
    message = str(caught.value)
    assert "tools.builtin" in message and removed in message and "get_current_time" in message


def test_unreadable_configuration_never_enables_tools(config_file: Path) -> None:
    """路径存在但不可读时不能退回全量启用。"""
    config_file.mkdir()
    with (
        pytest.raises(ToolConfigurationError, match="tools.toml"),
        load_tool_registry(load_tool_settings()),
    ):
        pytest.fail("无法读取配置时不应生成注册器")
