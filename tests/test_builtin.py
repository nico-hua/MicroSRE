"""验证只读模拟工具的调用约束和固定故障样本。"""

from datetime import UTC, datetime
from inspect import isabstract
from typing import Any, get_args

import pytest
from pydantic import ValidationError

from microsre.agent.messages import ToolCall
from microsre.tools.base import Tool
from microsre.tools.builtin import builtin_factories
from microsre.tools.builtin.data import ServiceName
from microsre.tools.builtin.tools import GetServiceStatus, QueryLogs, QueryMetrics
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
        parameters = QueryLogs.parameters

    assert isabstract(IncompleteTool)


def simulated_tools() -> tuple[Tool, ...]:
    """只构造查询固定样本的工具，不读取本机配置。"""
    factories = builtin_factories()
    return tuple(
        factories[name]() for name in ("query_logs", "query_metrics", "get_service_status")
    )


def query(tool: Tool, service: str, **options: int) -> dict[str, Any]:
    """按执行循环的调用约定校验参数、补齐默认值并执行工具。"""
    assert not isinstance(tool.parameters, dict)
    params = tool.parameters.model_validate({"service": service, **options}, strict=True)
    result = tool.execute(params.model_dump())
    assert isinstance(result, dict)
    return result


def test_tool_definitions_describe_available_queries() -> None:
    """模型可从工具定义获知服务范围、时间单位和取值边界。"""
    tools = simulated_tools()
    assert [tool.name for tool in tools] == ["query_logs", "query_metrics", "get_service_status"]
    assert get_args(ServiceName) == ("gateway", "order", "payment", "redis")
    for tool in tools:
        assert not isinstance(tool.parameters, dict)
        schema = tool.parameters.model_json_schema()
        fields = schema["properties"]
        assert "模拟" in tool.description and all(field["description"] for field in fields.values())
        assert schema["required"] == ["service"]
        assert fields["service"]["enum"] == list(get_args(ServiceName))
        assert schema["additionalProperties"] is False
        if tool.name == "get_service_status":
            assert set(fields) == {"service"}
            continue
        for key, maximum in (("window_minutes", 60), ("limit", 100)):
            field = fields[key]
            assert field["type"] == "integer"
            assert (field["minimum"], field["default"], field["maximum"]) == (1, 10, maximum)


def test_invalid_queries_are_rejected() -> None:
    """拒绝未知服务、额外字段、越界值和隐式类型转换。"""
    logs, metrics, status = simulated_tools()
    for tool in (logs, metrics, status):
        with pytest.raises(ValidationError):
            query(tool, "unknown")
    with pytest.raises(ValidationError):
        query(status, "redis", limit=1)
    for tool in (logs, metrics):
        assert not isinstance(tool.parameters, dict)
        for key, maximum in (("window_minutes", 60), ("limit", 100)):
            for value in (0, maximum + 1, True, "5"):
                with pytest.raises(ValidationError):
                    tool.parameters.model_validate({"service": "payment", key: value}, strict=True)


@pytest.mark.parametrize(("index", "key"), [(0, "logs"), (1, "metrics")])
def test_window_and_limit_keep_newest_samples(index: int, key: str) -> None:
    """以固定模拟时刻回溯，保留窗口起点，再取最近的若干条。"""
    tool = simulated_tools()[index]
    result = query(tool, "payment", window_minutes=5)
    assert result["as_of"] == "2026-01-01T12:00:00Z"
    assert [item["timestamp"] for item in result[key]] == [
        "2026-01-01T12:00:00Z",
        "2026-01-01T11:58:00Z",
        "2026-01-01T11:55:00Z",
    ]
    assert query(tool, "payment", window_minutes=1)[key] == result[key][:1]
    assert query(tool, "payment", limit=2)[key] == result[key][:2]
    assert len(query(tool, "payment")[key]) == 4
    assert len(query(tool, "payment", window_minutes=60, limit=100)[key]) == 5


def test_service_observations_match_across_sources() -> None:
    """关联同一请求的逐跳错误，并用独立连接探测核对 Redis 可用性。"""
    logs, metrics, status = simulated_tools()
    traces = set()
    for service in get_args(ServiceName):
        events = query(logs, service)
        samples = query(metrics, service)
        probe = query(status, service)
        assert events["service"] == samples["service"] == probe["service"] == service
        assert events["source"] == samples["source"] == probe["source"] == "simulated"
        assert events["as_of"] == samples["as_of"] == probe["as_of"] == "2026-01-01T12:00:00Z"
        assert probe["detail"]
        for event, point in zip(events["logs"], samples["metrics"], strict=True):
            assert event["timestamp"] == point["timestamp"]
            assert (event["level"] == "ERROR") == (point["error_rate_pct"] > 0)
        current, baseline = samples["metrics"][0], samples["metrics"][-1]
        assert current["error_rate_pct"] > baseline["error_rate_pct"] == 0
        latest = events["logs"][0]
        if service == "redis":
            assert probe["status"] == "unavailable"
            assert current["error_rate_pct"] == 100
            assert latest["trace_id"] is None
            continue
        assert probe["status"] == "degraded"
        assert current["p95_latency_ms"] > baseline["p95_latency_ms"]
        assert latest["trace_id"]
        traces.add(latest["trace_id"])
        if service == "payment":
            assert latest["message"] == "Redis connection refused"
        elif service == "order":
            assert "payment" in latest["message"]
        else:
            assert "order" in latest["message"]
    assert len(traces) == 1


def test_results_are_isolated_across_calls_and_investigations() -> None:
    """调用方修改返回的嵌套内容，不能改写下一次查询的模拟数据。"""
    for tool, other in zip(simulated_tools(), simulated_tools(), strict=True):
        result = query(tool, "payment")
        for key in ("logs", "metrics"):
            if key in result:
                result[key][0].clear()
                assert query(tool, "payment")[key][0]
        result.clear()
        fresh = query(tool, "payment")
        assert fresh and fresh == query(other, "payment")


def test_sample_queries_share_one_source_per_load() -> None:
    """本次加载中的查询共享同一数据源，下次加载重新创建实例。"""
    logs, metrics, status = simulated_tools()
    other, _, _ = simulated_tools()
    assert isinstance(logs, QueryLogs) and isinstance(other, QueryLogs)
    assert isinstance(metrics, QueryMetrics) and isinstance(status, GetServiceStatus)
    assert logs.data_source is metrics.data_source is status.data_source
    assert logs.data_source is not other.data_source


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
    assert "as_of" not in result
    invalid = ToolCall(tool_call_id="bad", name="get_current_time", arguments={"offset": 1})
    assert registry.execute(invalid).error_code == "invalid_arguments"
