"""验证只读演示工具的调用约束和固定故障样本。"""

from typing import Any, get_args

import pytest
from pydantic import ValidationError

from microsre.tools.base import Tool
from microsre.tools.demo import ServiceName, create_demo_tools


def query(tool: Tool, service: str, **options: int) -> dict[str, Any]:
    """按执行循环的调用约定校验参数、补齐默认值并执行工具。"""
    params = tool.parameters.model_validate({"service": service, **options}, strict=True)
    result = tool.execute(params.model_dump())
    assert isinstance(result, dict)
    return result


def test_tool_definitions_describe_available_queries() -> None:
    """模型可从工具定义获知服务范围、时间单位和取值边界。"""
    tools = create_demo_tools()
    assert [tool.name for tool in tools] == ["query_logs", "query_metrics", "get_service_status"]
    assert get_args(ServiceName) == ("gateway", "order", "payment", "redis")
    for tool in tools:
        schema = tool.parameters.model_json_schema()
        fields = schema["properties"]
        assert tool.description and all(field["description"] for field in fields.values())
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
    logs, metrics, status = create_demo_tools()
    for tool in (logs, metrics, status):
        with pytest.raises(ValidationError):
            query(tool, "unknown")
    with pytest.raises(ValidationError):
        query(status, "redis", limit=1)
    for tool in (logs, metrics):
        for key, maximum in (("window_minutes", 60), ("limit", 100)):
            for value in (0, maximum + 1, True, "5"):
                with pytest.raises(ValidationError):
                    tool.parameters.model_validate({"service": "payment", key: value}, strict=True)


@pytest.mark.parametrize(("index", "key"), [(0, "logs"), (1, "metrics")])
def test_window_and_limit_keep_newest_samples(index: int, key: str) -> None:
    """以固定演示时刻回溯，保留窗口起点，再取最近的若干条。"""
    tool = create_demo_tools()[index]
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
    logs, metrics, status = create_demo_tools()
    traces = set()
    for service in get_args(ServiceName):
        events = query(logs, service)
        samples = query(metrics, service)
        probe = query(status, service)
        assert events["service"] == samples["service"] == probe["service"] == service
        assert events["as_of"] == samples["as_of"] == probe["as_of"]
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
    """调用方修改返回的嵌套内容，不能改写下一次查询的演示数据。"""
    for tool, other in zip(create_demo_tools(), create_demo_tools(), strict=True):
        result = query(tool, "payment")
        for key in ("logs", "metrics"):
            if key in result:
                result[key][0].clear()
                assert query(tool, "payment")[key][0]
        result.clear()
        fresh = query(tool, "payment")
        assert fresh and fresh == query(other, "payment")
