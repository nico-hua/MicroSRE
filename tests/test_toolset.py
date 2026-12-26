"""验证工具集展开、注册边界与演示数据源的生命周期。"""

from collections.abc import Sequence
from dataclasses import dataclass

import pytest

from microsre.tools.base import Tool
from microsre.tools.demo import DemoToolset, create_demo_tools
from microsre.tools.demo.data import DemoDataSource
from microsre.tools.demo.tools import GetServiceStatus, QueryLogs, QueryMetrics
from microsre.tools.registry import ToolRegistry
from microsre.tools.toolset import Toolset, collect_tools
from tests.fakes import FakeTool


@dataclass
class StaticToolset:
    """按指定顺序提供工具，用于组合多个独立工具集。"""

    name: str
    tools: Sequence[Tool]
    description = "仅供本地装配使用的工具集描述"

    def get_tools(self) -> Sequence[Tool]:
        """返回原始工具序列。"""
        return self.tools


def test_empty_toolsets_provide_no_tools() -> None:
    """没有工具集或工具集为空时都可以正常装配。"""
    assert not collect_tools([])
    assert not collect_tools([StaticToolset("empty", [])])


def test_single_toolset_only_exposes_tool_definitions() -> None:
    """模型只看到具体工具的名称、描述和参数，不接收工具集元数据。"""
    tool = FakeTool({})
    source: Toolset = StaticToolset("internal_logs", [tool])
    tools = collect_tools([source])
    assert len(tools) == 1 and tools[0] is tool
    (definition,) = ToolRegistry(tools).get_definitions()
    assert set(definition) == {"name", "description", "parameters"}
    assert definition["name"] == "query_logs"
    assert definition["description"] == tool.description
    assert source.name not in str(definition) and source.description not in str(definition)


def test_collect_preserves_order_and_instances_across_toolsets() -> None:
    """按传入顺序展开各组，组内也不重新排序或复制工具。"""
    logs = FakeTool({}, name="z_logs")
    metrics = FakeTool({}, name="a_metrics")
    status = FakeTool({}, name="status")
    groups = [
        StaticToolset("telemetry", [logs, metrics]),
        StaticToolset("empty", []),
        StaticToolset("health", (status,)),
    ]
    assert list(collect_tools(groups)) == [logs, metrics, status]
    assert ToolRegistry(collect_tools(groups)).list_names() == ["z_logs", "a_metrics", "status"]


@pytest.mark.parametrize("name", ["", " ", "\t\n"])
def test_blank_toolset_name_is_rejected(name: str) -> None:
    """即使没有提供工具也要校验工具集名称。"""
    with pytest.raises(ValueError, match="工具集名称"):
        collect_tools([StaticToolset(name, [])])


def test_duplicate_toolset_name_is_rejected_even_with_distinct_tools() -> None:
    """同一次装配中工具集名称必须唯一。"""
    first = StaticToolset("backend", [FakeTool({}, name="logs")])
    second = StaticToolset("backend", [FakeTool({}, name="metrics")])
    with pytest.raises(ValueError, match="backend"):
        collect_tools([first, second])


def test_cross_toolset_tool_conflict_is_checked_at_registration() -> None:
    """展开时保留重名工具，交给注册中心统一拒绝。"""
    groups = [StaticToolset(name, [FakeTool({})]) for name in ("primary", "replica")]
    tools = collect_tools(groups)
    assert len(tools) == 2
    with pytest.raises(ValueError, match="query_logs"):
        ToolRegistry(tools)


def demo_source(tool: Tool) -> DemoDataSource:
    """只有具体演示工具才需要持有演示数据源。"""
    assert isinstance(tool, (QueryLogs, QueryMetrics, GetServiceStatus))
    return tool.data_source


def test_demo_reuses_tools_and_one_data_source() -> None:
    """重复展开同一演示工具集复用三个实例和它们共享的数据源。"""
    demo = DemoToolset()
    tools = demo.get_tools()
    assert [tool.name for tool in tools] == ["query_logs", "query_metrics", "get_service_status"]
    assert isinstance(demo.data_source, DemoDataSource)
    for tool, again in zip(tools, collect_tools([demo]), strict=True):
        assert tool is again
        assert demo_source(tool) is demo.data_source


def test_demo_instances_and_compatibility_entry_are_independent() -> None:
    """独立工具集和兼容入口各自创建工具及数据源。"""
    first, second = DemoToolset(), DemoToolset()
    assert first.data_source is not second.data_source
    groups = (first.get_tools(), second.get_tools(), create_demo_tools())
    for left, right, other in zip(*groups, strict=True):
        assert left is not right and left is not other and right is not other
        assert demo_source(left) is first.data_source
        assert demo_source(right) is second.data_source
        assert demo_source(other) is not first.data_source
        assert demo_source(other) is not second.data_source
