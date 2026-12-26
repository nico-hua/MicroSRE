"""从隔离的工作目录验证工具配置、按需构造、注册顺序和并发上限。"""

from pathlib import Path
from unittest.mock import patch

import pytest
from mcp import types

from microsre.agent.messages import ToolCall
from microsre.agent.stats import ExecutionStats
from microsre.config.tools import ToolConfigurationError, load_tool_settings
from microsre.tools.builtin.tools import GetServiceStatus, QueryLogs, QueryMetrics
from microsre.tools.loader import load_tool_registry

ALL_NAMES = ["get_current_time", "query_logs", "query_metrics", "get_service_status"]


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
    with load_tool_registry() as registry:
        assert registry.max_concurrency == 4
        assert registry.list_names() == ALL_NAMES
        assert [item["name"] for item in registry.get_definitions()] == ALL_NAMES


def test_example_matches_default_registration(config_file: Path) -> None:
    """仓库示例可直接使用，覆盖当前默认清单。"""
    example = Path(__file__).resolve().parents[1] / "tools.example.toml"
    config_file.write_bytes(example.read_bytes())
    assert load_tool_settings().builtin == ALL_NAMES
    with load_tool_registry() as registry:
        assert registry.max_concurrency == 4
        assert registry.list_names() == ALL_NAMES


@pytest.mark.parametrize(("selection", "names"), [("", ALL_NAMES), ("builtin = []", [])])
def test_serial_limit_does_not_change_selection(
    config_file: Path, selection: str, names: list[str]
) -> None:
    """设为串行不限制注册数量，未启用任何工具时仍保留配置。"""
    config_file.write_text(f"[tools]\nmax_concurrency = 1\n{selection}", encoding="utf-8")
    assert load_tool_settings().max_concurrency == 1
    with (
        patch("microsre.tools.loader.mcp_connections", side_effect=AssertionError),
        load_tool_registry() as registry,
    ):
        assert registry.list_names() == names
        assert registry.max_concurrency == 1
        assert registry.for_run(ExecutionStats()).max_concurrency == 1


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
        with load_tool_registry() as registry:
            assert registry.list_names() == ["cluster__pods"]
            assert registry.max_concurrency == 7
            assert registry.for_run(ExecutionStats()).max_concurrency == 7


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
        load_tool_registry(),
    ):
        pytest.fail("非法并发上限不应生成注册器")
    message = str(caught.value)
    assert "tools.toml" in message and "max_concurrency" in message and "正整数" in message
    assert "private-marker" not in message and "private.invalid" not in message


@pytest.mark.parametrize("names", [[], ["get_current_time"]])
def test_unselected_data_source_is_never_created(config_file: Path, names: list[str]) -> None:
    """禁用全部工具或只查当前时间时不初始化模拟数据源。"""
    config_file.write_text(f"[tools]\nbuiltin = {names!r}", encoding="utf-8")
    with (
        patch("microsre.tools.builtin.SimulatedDataSource", side_effect=AssertionError),
        load_tool_registry() as registry,
    ):
        assert registry.list_names() == names
        denied = registry.execute(ToolCall(tool_call_id="off", name="query_logs"))
        assert denied.error_code == "unknown_tool" and denied.tool_call_id == "off"


def test_selection_is_ordered_lazy_and_isolated(config_file: Path) -> None:
    """按配置顺序装配，禁用的工具不构造，两次加载也不共享样本实例。"""
    config_file.write_text(
        '[tools]\nbuiltin = ["get_service_status", "query_logs"]', encoding="utf-8"
    )
    with (
        patch.object(QueryMetrics, "__init__", side_effect=AssertionError),
        load_tool_registry() as registry,
    ):
        assert registry.list_names() == ["get_service_status", "query_logs"]
        assert registry.get("query_metrics") is None
        status, logs = registry.get("get_service_status"), registry.get("query_logs")
        assert status and isinstance(status.tool, GetServiceStatus)
        assert logs and isinstance(logs.tool, QueryLogs)
        assert status.tool.data_source is logs.tool.data_source
        with load_tool_registry() as second:
            other = second.get("query_logs")
        assert other and isinstance(other.tool, QueryLogs)
        assert other.tool.data_source is not logs.tool.data_source


@pytest.mark.parametrize(
    ("content", "hint"),
    [
        ("[tools", "TOML"),
        ("builtin = []", "tools"),
        ("[tools]\nbuiltins = []", "builtin"),
        ("[other]\nbuiltin = []", "tools"),
        ("tools = false", "tools"),
        ('[tools]\nbuiltin = "query_logs"', "builtin"),
        ('[tools]\nbuiltin = ["query_logs", 4]', "builtin"),
        ("[tools]\nbuiltin = [true]", "builtin"),
        ('[tools]\nbuiltin = ["  "]', "builtin"),
        ('[tools]\nbuiltin = ["query_logs", "unavailable"]', "unavailable"),
        ('[tools]\nbuiltin = ["query_logs", "query_logs"]', "重复"),
    ],
)
def test_invalid_selection_fails_before_creating_tools(
    config_file: Path, content: str, hint: str
) -> None:
    """拼写、类型和名称错误必须在调用任何已选工厂之前暴露。"""
    config_file.write_text(content, encoding="utf-8")
    with patch.object(QueryLogs, "__init__", side_effect=AssertionError):
        with pytest.raises(ToolConfigurationError) as error, load_tool_registry():
            pytest.fail("非法配置不应生成注册器")
    assert "tools.toml" in str(error.value) and hint in str(error.value)


def test_unreadable_configuration_never_enables_tools(config_file: Path) -> None:
    """路径存在但不可读时不能退回全量启用。"""
    config_file.mkdir()
    with pytest.raises(ToolConfigurationError, match="tools.toml"), load_tool_registry():
        pytest.fail("无法读取配置时不应生成注册器")
