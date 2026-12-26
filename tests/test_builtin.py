"""验证系统工具的接口约束和真实时钟。"""

from datetime import UTC, datetime
from inspect import isabstract

from microsre.agent.messages import ToolCall
from microsre.tools.base import Tool
from microsre.tools.builtin import builtin_factories
from microsre.tools.builtin.current_time import GetCurrentTime
from microsre.tools.registry import ToolRegistry


def test_builtin_tools_inherit_tool_and_implement_execute() -> None:
    """工厂提供的每个内置工具都显式继承 Tool 并实现自己的执行方法。"""
    for name, factory in builtin_factories().items():
        tool_type = type(factory())
        assert Tool in tool_type.__mro__, name
        assert "execute" in vars(tool_type) and tool_type.execute is not Tool.execute, name


def test_tool_subclass_requires_execute() -> None:
    """显式继承接口时，遗漏执行方法的工具应保持抽象。"""

    class IncompleteTool(Tool):
        """模拟只提供工具元数据的实现。"""

        name = "incomplete"
        description = "缺少执行方法"
        parameters = GetCurrentTime.parameters

    assert isabstract(IncompleteTool)


def test_current_time_is_utc_and_matches_unix_seconds() -> None:
    """同一次调用的两种时间格式指向系统当前时刻，拒绝模型自定义时钟。"""
    registry = ToolRegistry([builtin_factories()["get_current_time"]()])
    before = int(datetime.now(UTC).timestamp())
    response = registry.execute(ToolCall(tool_call_id="now", name="get_current_time"))
    after = int(datetime.now(UTC).timestamp())
    assert response.tool_call_id == "now" and response.status == "success"
    result = response.result
    assert isinstance(result, dict) and result["source"] == "system_clock"
    assert isinstance(result["iso8601"], str) and result["iso8601"].endswith("Z")
    instant = datetime.fromisoformat(result["iso8601"])
    assert type(result["unix_timestamp"]) is int
    assert before <= result["unix_timestamp"] <= after
    assert instant.timestamp() == result["unix_timestamp"]
    assert set(result) == {"source", "iso8601", "unix_timestamp"}
    invalid = ToolCall(tool_call_id="bad", name="get_current_time", arguments={"offset": 1})
    assert registry.execute(invalid).error_code == "invalid_arguments"
