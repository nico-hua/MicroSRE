"""验证工具注册、注册失败后的状态以及模型可见定义的隔离。"""

from unittest.mock import patch

import pytest
from pydantic import Field, RootModel

from microsre.agent.loop import AgentLoop
from microsre.agent.messages import Message, ToolCall
from microsre.agent.stats import ExecutionStats
from microsre.tools.base import DEFAULT_TOOL_TIMEOUT_SECONDS, describe_tool
from microsre.tools.registry import RegisteredTool, ToolRegistry
from tests.fakes import FakeClock, FakeLLM, FakeTool, LogQuery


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


def test_injected_registry_reuses_definitions_and_isolates_each_run() -> None:
    """同一注册器跨调查复用工具和 Schema，每次调查都可重新执行三次相同查询。"""
    tool = FakeTool({"order": "OK"})
    calls = [
        ToolCall(tool_call_id=str(i), name=tool.name, arguments={"service": "order"})
        for i in range(4)
    ]
    batch = Message(role="assistant", tool_calls=calls)
    llm = FakeLLM(batch, batch)
    with patch.object(LogQuery, "model_json_schema", wraps=LogQuery.model_json_schema) as build:
        registry = ToolRegistry([tool])
        agent = AgentLoop(llm, registry=registry, max_steps=1)
        first = agent.run("第一次")
        second = agent.run("第二次")
        build.assert_called_once()
    assert len(tool.calls) == 6
    assert first.stats is not second.stats
    for result in (first, second):
        assert (result.stats.tool_call_count, result.stats.tool_execution_count) == (4, 3)
        feedback = [m.tool_result for m in result.messages if m.tool_result]
        assert [item.tool_call_id for item in feedback] == ["0", "1", "2", "3"]
        assert [item.error_code for item in feedback] == [None, None, None, "duplicate_call"]
    assert llm.tools[0] == llm.tools[1] == registry.get_definitions()


def test_run_clocks_and_statistics_do_not_overwrite_one_another() -> None:
    """从同一注册器创建两个调查，交错执行时只有第一个时钟走到超时。"""
    first_clock, second_clock = FakeClock(), FakeClock()

    class SlowLog(FakeTool):
        """仅推进第一项调查使用的时钟。"""

        def execute(self, arguments: dict[str, object]) -> str:
            """模拟查询耗尽默认超时。"""
            first_clock.sleep(30)
            return "OK"

    registry = ToolRegistry([SlowLog({})])
    first_stats, second_stats = ExecutionStats(), ExecutionStats()
    first = registry.for_run(first_stats, clock=first_clock)
    second = registry.for_run(second_stats, clock=second_clock)
    call = ToolCall(tool_call_id="a", name="query_logs", arguments={"service": "order"})
    assert first.execute(call).error_code == "tool_timeout"
    assert second.execute(call).result == "OK"
    assert first.execute(call).error_code == "tool_timeout"
    assert first_stats.tool_call_count == first_stats.tool_execution_count == 2
    assert second_stats.tool_call_count == second_stats.tool_execution_count == 1


@pytest.mark.parametrize("tools", [[], [FakeTool({})]])
def test_explicit_tools_and_registry_cannot_silently_override_each_other(
    tools: list[FakeTool],
) -> None:
    """两种注入方式同时指定时应在模型请求前报告冲突。"""
    with pytest.raises(ValueError, match="registry"):
        AgentLoop(FakeLLM(), tools=tools, registry=ToolRegistry())
