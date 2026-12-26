"""离线验证对象 Schema 的注册、参数校验及跨调查复用。"""

from copy import deepcopy
from typing import Any
from unittest.mock import patch

import pytest
from jsonschema import Draft202012Validator
from pydantic import JsonValue

from microsre.agent.messages import ToolCall
from microsre.agent.stats import ExecutionStats
from microsre.tools.base import ToolArgumentError
from microsre.tools.registry import ToolRegistry
from tests.fakes import FakeTool


class SchemaTool:
    """记录实际收到的参数，使用原生 JSON Schema 声明输入。"""

    name = "sample-1"
    description = "查询本地样本"

    def __init__(self, schema: dict[str, Any]) -> None:
        """保留可变 Schema 以检查注册快照是否独立。"""
        self.parameters = schema
        self.calls: list[dict[str, Any]] = []

    def execute(self, arguments: dict[str, Any]) -> str:
        """只记录通过校验的请求。"""
        self.calls.append(arguments)
        return "ok"


def request(call_id: str, **arguments: JsonValue) -> ToolCall:
    """构造同一工具的不同调用。"""
    return ToolCall(tool_call_id=call_id, name=SchemaTool.name, arguments=arguments)


@pytest.mark.parametrize("name", ["工具", "a.b", "a b", "a/b", "a\n", "a" * 65])
def test_invalid_tool_name_cannot_be_registered(name: str) -> None:
    """所有工具名称都必须符合模型端允许的 ASCII 字符和长度。"""
    registry = ToolRegistry()
    with pytest.raises(ValueError, match="名称"):
        registry.register(FakeTool({}, name=name))
    valid = "A0_-" * 16
    registry.register(FakeTool({}, name=valid))
    assert registry.list_names() == [valid]


@pytest.mark.parametrize(
    "schema",
    [
        {},
        {"type": "array"},
        {"type": "object", "properties": []},
        {"type": "object", "properties": {"x": {"type": "private-marker"}}},
        {"type": "object", "properties": {"timeout_seconds": {"type": "number"}}},
        {"type": "object", "required": ["timeout_seconds"]},
        {"type": "object", "allOf": [{"properties": {"timeout_seconds": {}}}]},
        {"type": "object", "properties": {"x": {"$ref": "#/$defs/missing"}}},
        {"type": "object", "$ref": "#/type"},
        {"type": "object", "$ref": "#"},
        {"type": "object", "$ref": "#/extra", "extra": {"$ref": "other.json"}},
        {"type": "object", "$schema": "https://example.invalid/private-marker"},
        {"type": "object", "default": float("nan")},
    ],
)
def test_bad_schema_is_rejected_atomically(schema: dict[str, Any]) -> None:
    """注册失败不暴露 Schema 内容，也不占用工具名。"""
    registry = ToolRegistry([FakeTool({})])
    with pytest.raises(ValueError) as caught:
        registry.register(SchemaTool(schema))
    assert "private-marker" not in str(caught.value)
    assert registry.list_names() == ["query_logs"]
    registry.register(SchemaTool({"type": "object"}))
    assert registry.list_names() == ["query_logs", SchemaTool.name]


@pytest.mark.parametrize("keyword", ["$ref", "$dynamicRef", "$recursiveRef"])
@pytest.mark.parametrize("uri", ["https://example.invalid/private-marker", "other.json", "file:/x"])
def test_external_references_are_rejected_before_use(keyword: str, uri: str) -> None:
    """即使引用位于尚未使用的子定义中，也不能在执行时访问文件或网络。"""
    schema = {"type": "object", "$defs": {"x": {"anyOf": [{keyword: uri}]}}}
    with pytest.raises(ValueError) as caught:
        ToolRegistry([SchemaTool(schema)])
    assert uri not in str(caught.value)


def test_schema_snapshot_and_local_references_are_reused() -> None:
    """本地引用按注册时的定义解析，外部修改不能改变模型描述或校验结果。"""
    schema = {
        "type": "object",
        "$defs": {"limit": {"type": "integer", "minimum": 1, "maximum": 10}},
        "properties": {"limit": {"$ref": "#/$defs/limit"}},
        "required": ["limit"],
        "additionalProperties": False,
    }
    original = deepcopy(schema)
    tool = SchemaTool(schema)
    with patch.object(
        Draft202012Validator, "check_schema", wraps=Draft202012Validator.check_schema
    ) as check:
        registry = ToolRegistry([tool])
        tool.parameters["$defs"]["limit"]["maximum"] = 100
        registry.get_definitions()[0]["parameters"]["$defs"].clear()
        session = registry.for_run(ExecutionStats())
        assert session.get_definitions()[0]["parameters"] == original
        assert session.execute(request("bad", limit=11)).error_code == "invalid_arguments"
        assert session.execute(request("good", limit=10)).result == "ok"
        check.assert_called_once()
    assert tool.calls == [{"limit": 10}]


@pytest.mark.parametrize(
    "arguments",
    [
        {},
        {"service": 42},
        {"service": "private-marker"},
        {"service": "order", "private-marker": "secret"},
    ],
)
def test_schema_failures_never_reach_tool_or_expose_values(arguments: dict[str, JsonValue]) -> None:
    """参数不符时仅计请求次数，不回显输入值、限制值或服务端 Schema 原文。"""
    tool = SchemaTool(
        {
            "type": "object",
            "properties": {"service": {"type": "string", "enum": ["order", "schema-marker"]}},
            "required": ["service"],
            "additionalProperties": False,
        }
    )
    stats = ExecutionStats()
    result = ToolRegistry([tool], stats=stats).execute(request("bad", **arguments))
    assert result.tool_call_id == "bad" and result.error_code == "invalid_arguments"
    assert result.error and "marker" not in result.error and "secret" not in result.error
    assert stats.tool_call_count == 1 and stats.tool_execution_count == 0
    assert not tool.calls


def test_open_schema_preserves_arguments_but_forbids_timeout() -> None:
    """未限制的附加字段原样传递，默认值只作注解，超时始终由本地决定。"""
    schema = {"type": "object", "properties": {"limit": {"type": "integer", "default": 10}}}
    tool = SchemaTool(schema)
    registry = ToolRegistry([tool])
    assert registry.get_definitions()[0]["parameters"] == schema
    assert registry.execute(request("bad", timeout_seconds=300)).error_code == "invalid_arguments"
    assert registry.execute(request("bad", extra=float("nan"))).error_code == "invalid_arguments"
    call = request("ok", extra={"tags": ["a"]})
    assert registry.execute(call).status == "success"
    assert tool.calls == [{"extra": {"tags": ["a"]}}]
    tool.calls[0]["extra"]["tags"].clear()
    assert call.arguments == {"extra": {"tags": ["a"]}}


def test_schema_duplicate_detection_ignores_nested_key_order() -> None:
    """规范化 JSON 后判重，调用 ID 和对象键顺序不影响连续次数。"""
    tool = SchemaTool({"type": "object"})
    stats = ExecutionStats()
    registry = ToolRegistry([tool], stats=stats)
    for i in range(3):
        assert registry.execute(request(str(i), tags={"a": 1, "b": 2})).status == "success"
    fourth = registry.execute(request("4", tags={"b": 2, "a": 1}))
    assert fourth.error_code == "duplicate_call"
    assert stats.tool_call_count == 4 and stats.tool_execution_count == len(tool.calls) == 3


def test_tool_can_reject_arguments_after_local_validation() -> None:
    """执行端拒绝通过本地校验的参数时，保留执行次数并隐藏异常原文。"""

    class RejectingTool(SchemaTool):
        """模拟执行时才能发现的业务约束。"""

        def execute(self, arguments: dict[str, Any]) -> str:
            """拒绝请求并附上不可信的错误信息。"""
            raise ToolArgumentError("private-marker")

    stats = ExecutionStats()
    registry = ToolRegistry([RejectingTool({"type": "object"})], stats=stats)
    result = registry.execute(request("rejected"))
    assert result.tool_call_id == "rejected" and result.error_code == "invalid_arguments"
    assert result.error and "private-marker" not in result.error
    assert stats.tool_call_count == stats.tool_execution_count == 1
