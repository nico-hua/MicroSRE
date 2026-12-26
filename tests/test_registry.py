"""验证工具注册、注册失败后的状态以及模型可见定义的隔离。"""

from unittest.mock import patch

import pytest
from pydantic import Field, RootModel

from microsre.tools.base import DEFAULT_TOOL_TIMEOUT_SECONDS, describe_tool
from microsre.tools.registry import RegisteredTool, ToolRegistry
from tests.fakes import FakeTool, LogQuery


def test_empty_registry_and_unknown_lookup() -> None:
    """空注册中心没有工具，查找不存在的名称不会创建记录。"""
    registry = ToolRegistry()
    assert registry.get("missing") is None
    assert registry.list_names() == []
    assert registry.get_definitions() == []


def test_register_keeps_instance_and_separates_execution_metadata() -> None:
    """注册保留原工具实例，默认超时只供本地执行使用。"""
    registry = ToolRegistry()
    tool = FakeTool({})
    registry.register(tool)

    entry = registry.get(tool.name)
    assert isinstance(entry, RegisteredTool)
    assert entry.tool is tool
    assert entry.timeout_seconds == DEFAULT_TOOL_TIMEOUT_SECONDS == 30.0
    assert entry.definition == describe_tool(tool)
    assert registry.get_definitions() == [entry.definition]
    assert "timeout_seconds" not in str(entry.definition)
    assert tool.calls == []


def test_batch_and_later_registration_preserve_order() -> None:
    """构造时的批量注册与后续单个注册按相同规则处理，名称不排序。"""
    first = FakeTool({}, name="z_logs")
    second = FakeTool({}, name="a_logs")
    second.timeout_seconds = 12.5
    registry = ToolRegistry([first, second])
    registry.register(FakeTool({}, name="m_logs"))

    names = ["z_logs", "a_logs", "m_logs"]
    assert registry.list_names() == names
    assert [item["name"] for item in registry.get_definitions()] == names
    entry = registry.get("a_logs")
    assert entry is not None and entry.tool is second
    assert entry.timeout_seconds == 12.5
    assert "timeout_seconds" not in str(registry.get_definitions())
    assert registry.get("unknown") is None


@pytest.mark.parametrize("name", ["", " ", "\t\n"])
def test_blank_name_is_rejected(name: str) -> None:
    """名称为空或全为空白时拒绝注册。"""
    registry = ToolRegistry()
    with pytest.raises(ValueError, match="名称"):
        registry.register(FakeTool({}, name=name))
    assert registry.list_names() == []


def test_duplicate_never_replaces_existing_tool() -> None:
    """批量和单个注册均拒绝重名，原有实例和定义不能被覆盖。"""
    original = FakeTool({})
    duplicate = FakeTool({})
    duplicate.description = "另一个工具"
    with pytest.raises(ValueError, match=original.name):
        ToolRegistry([original, duplicate])

    registry = ToolRegistry([original])
    with pytest.raises(ValueError, match=original.name):
        registry.register(duplicate)
    entry = registry.get(original.name)
    assert entry is not None and entry.tool is original
    assert registry.get_definitions() == [describe_tool(original)]


@pytest.mark.parametrize("value", [True, 0, -1, float("nan"), float("inf")])
def test_invalid_timeout_does_not_reserve_name(value: float) -> None:
    """超时校验失败后保留原记录，修正配置后可使用同一名称注册。"""
    original = FakeTool({})
    registry = ToolRegistry([original])
    bad = FakeTool({}, name="new_tool")
    bad.timeout_seconds = value
    with pytest.raises(ValueError, match="timeout_seconds"):
        registry.register(bad)

    assert registry.get(bad.name) is None
    assert registry.list_names() == [original.name]
    assert registry.get_definitions() == [describe_tool(original)]
    bad.timeout_seconds = 60.0
    registry.register(bad)
    assert registry.list_names() == [original.name, bad.name]


def test_invalid_schema_never_publishes_partial_entry() -> None:
    """参数必须是对象，执行超时也不能通过字段别名暴露给模型。"""

    class AliasedTimeout(LogQuery):
        """模拟误将超时字段加入工具定义。"""

        duration: float = Field(alias="timeout_seconds")

    registry = ToolRegistry()
    tool = FakeTool({})
    tool.parameters = AliasedTimeout
    with pytest.raises(ValueError, match="timeout_seconds"):
        registry.register(tool)
    tool.parameters = RootModel[list[str]]
    with pytest.raises(ValueError, match="对象"):
        registry.register(tool)

    assert registry.get(tool.name) is None
    assert registry.list_names() == registry.get_definitions() == []
    tool.parameters = LogQuery
    registry.register(tool)
    assert registry.get_definitions() == [describe_tool(tool)]


def test_definitions_are_cached_and_isolated_on_both_read_paths() -> None:
    """修改列表、查询结果和嵌套 Schema 都不会污染缓存或触发重新生成。"""
    tool = FakeTool({})
    expected = describe_tool(tool)
    with patch.object(LogQuery, "model_json_schema", wraps=LogQuery.model_json_schema) as build:
        registry = ToolRegistry([tool])
        build.assert_called_once()
        entry = registry.get(tool.name)
        assert entry is not None
        entry.definition["parameters"]["required"].clear()
        definitions = registry.get_definitions()
        definitions[0]["name"] = "overwritten"
        definitions[0]["parameters"]["properties"]["limit"]["maximum"] = 1
        definitions.clear()
        registry.list_names().clear()

        assert registry.list_names() == [tool.name]
        assert registry.get_definitions() == [expected]
        assert entry.definition == expected
        build.assert_called_once()


def test_instances_have_independent_tools() -> None:
    """不同注册中心可使用同名工具，注册行为互不影响。"""
    first = FakeTool({})
    second = FakeTool({})
    left = ToolRegistry([first])
    right = ToolRegistry([second])
    left.register(FakeTool({}, name="extra"))

    left_entry = left.get(first.name)
    right_entry = right.get(second.name)
    assert left_entry is not None and left_entry.tool is first
    assert right_entry is not None and right_entry.tool is second
    assert right.get("extra") is None
    assert right.list_names() == [second.name]
