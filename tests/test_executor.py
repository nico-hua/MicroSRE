"""直接验证单次调查内的工具执行、异常隔离与统计。"""

from typing import Any

import pytest
from pydantic import JsonValue, field_validator

from microsre.agent.messages import ToolCall, ToolResult
from microsre.agent.stats import ExecutionStats
from microsre.tools.executor import ToolExecutor
from microsre.tools.registry import ToolRegistry
from tests.fakes import FakeClock, FakeTool, LogQuery


def log_call(call_id: str, **arguments: JsonValue) -> ToolCall:
    """构造带独立调用标识的查询，保留模型原始参数。"""
    return ToolCall(tool_call_id=call_id, name="query_logs", arguments=arguments)


def test_success_uses_defaults_without_mutating_nested_arguments() -> None:
    """即使参数校验器修改嵌套列表，也不能改写消息中的原始请求。"""

    class TaggedQuery(LogQuery):
        """带标签的日志查询。"""

        tags: list[str]

        @field_validator("tags", mode="before")
        @classmethod
        def add_tag(cls, tags: list[str]) -> list[str]:
            """模拟工具校验器就地补充标签。"""
            tags.append("validated")
            return tags

    tool = FakeTool({"payment": "OK"})
    tool.parameters = TaggedQuery
    stats = ExecutionStats()
    executor = ToolExecutor(ToolRegistry([tool]), stats)
    call = log_call("log-1", service="payment", tags=["test"])
    original = call.model_copy(deep=True)

    result = executor.execute(call)

    assert result == ToolResult(tool_call_id="log-1", status="success", result="OK")
    assert tool.calls == [{"service": "payment", "limit": 10, "tags": ["test", "validated"]}]
    assert call == original
    assert stats.tool_call_count == stats.tool_execution_count == 1


def test_unknown_tool_only_counts_as_request() -> None:
    """工具未注册时原样关联调用 ID，不回显参数。"""
    stats = ExecutionStats()
    executor = ToolExecutor(ToolRegistry(), stats)
    result = executor.execute(log_call("missing", service="private-marker"))
    assert result.tool_call_id == "missing" and result.error_code == "unknown_tool"
    assert "private-marker" not in result.model_dump_json()
    assert (stats.tool_call_count, stats.tool_execution_count) == (1, 0)


@pytest.mark.parametrize(
    "arguments",
    [
        {},
        {"service": "payment", "limit": "10"},
        {"service": "payment", "limit": 0},
        {"service": "payment", "token": "private-marker"},
        {"service": "payment", "timeout_seconds": 100},
    ],
)
def test_invalid_arguments_never_reach_tool(arguments: dict[str, JsonValue]) -> None:
    """严格拒绝缺字段、类型错误、越界和额外参数。"""
    tool = FakeTool({})
    stats = ExecutionStats()
    executor = ToolExecutor(ToolRegistry([tool]), stats)
    result = executor.execute(log_call("bad", **arguments))
    assert result.status == "error" and result.error_code == "invalid_arguments"
    assert result.tool_call_id == "bad" and "private-marker" not in result.model_dump_json()
    assert not tool.calls
    assert (stats.tool_call_count, stats.tool_execution_count) == (1, 0)


@pytest.mark.parametrize(
    ("error", "code"),
    [
        (ValueError, "invalid_arguments"),
        (TypeError, "execution_error"),
        (TimeoutError, "execution_error"),
    ],
)
def test_validator_errors_are_sanitized_before_execution(error: type[Exception], code: str) -> None:
    """区分参数不合规和校验器故障，校验期的超时也不属于工具执行超时。"""

    class BrokenQuery(LogQuery):
        """模拟自定义校验器报错。"""

        @field_validator("service")
        @classmethod
        def validate_service(cls, value: str) -> str:
            """故意在异常中带入敏感值，检查执行器是否过滤。"""
            raise error(f"internal-detail: {value}")

    tool = FakeTool({})
    tool.parameters = BrokenQuery
    stats = ExecutionStats()
    executor = ToolExecutor(ToolRegistry([tool]), stats)
    result = executor.execute(log_call("validator", service="private-marker"))
    assert result.tool_call_id == "validator" and result.error_code == code
    assert (
        result.error
        and "private-marker" not in result.error
        and "internal-detail" not in result.error
    )
    assert (stats.tool_call_count, stats.tool_execution_count) == (1, 0)
    assert not tool.calls


def test_failed_tool_does_not_block_the_next_request() -> None:
    """进入工具后抛错计入执行次数，后续请求仍然成功。"""
    tool = FakeTool({"payment": RuntimeError("private-marker"), "order": "OK"})
    stats = ExecutionStats()
    executor = ToolExecutor(ToolRegistry([tool]), stats)
    failed = executor.execute(log_call("fail", service="payment"))
    success = executor.execute(log_call("next", service="order"))
    assert failed.tool_call_id == "fail" and failed.error_code == "execution_error"
    assert failed.error and "private-marker" not in failed.error
    assert success == ToolResult(tool_call_id="next", status="success", result="OK")
    assert stats.tool_call_count == stats.tool_execution_count == len(tool.calls) == 2


def test_three_timeouts_then_duplicate_keep_all_ids_and_counts() -> None:
    """补齐默认值、忽略键顺序与调用 ID 后，前三次超时，第四次只回填重复错误。"""
    tool = FakeTool({"payment": TimeoutError("private-marker")})
    stats = ExecutionStats()
    executor = ToolExecutor(ToolRegistry([tool]), stats)
    calls = [
        log_call("a", service="payment"),
        log_call("b", limit=10, service="payment"),
        log_call("c", service="payment", limit=10),
        log_call("d", service="payment"),
    ]
    results = [executor.execute(call) for call in calls]

    assert [(r.tool_call_id, r.error_code) for r in results] == [
        ("a", "tool_timeout"),
        ("b", "tool_timeout"),
        ("c", "tool_timeout"),
        ("d", "duplicate_call"),
    ]
    assert all(r.status == "error" and "private-marker" not in r.model_dump_json() for r in results)
    assert stats.tool_call_count == 4
    assert stats.tool_execution_count == len(tool.calls) == 3


def test_duplicate_state_is_local_to_executor_and_resets_on_change() -> None:
    """共用注册中心的执行器独立判重，修改参数或更换工具后重新计数。"""
    logs = FakeTool({"order": "OK"})
    other = FakeTool({"order": "other"}, name="other")
    registry = ToolRegistry([logs, other])
    first_stats, second_stats = ExecutionStats(), ExecutionStats()
    first = ToolExecutor(registry, first_stats)
    second = ToolExecutor(registry, second_stats)
    call = log_call("same", service="order")

    for _ in range(3):
        assert first.execute(call).status == "success"
    assert first.execute(call).error_code == "duplicate_call"
    assert second.execute(call).status == "success"
    assert first.execute(call).error_code == "duplicate_call"
    assert first.execute(log_call("changed", service="order", limit=5)).status == "success"
    for _ in range(3):
        assert first.execute(call).status == "success"
    assert first.execute(call.model_copy(update={"name": "other"})).result == "other"
    assert first.execute(call).status == "success"
    assert (first_stats.tool_call_count, first_stats.tool_execution_count) == (11, 9)
    assert (second_stats.tool_call_count, second_stats.tool_execution_count) == (1, 1)


@pytest.mark.parametrize("late", ["private-marker", RuntimeError("private-marker")])
def test_default_timeout_discards_late_data_and_errors(late: str | Exception) -> None:
    """普通工具在默认时限到达时返回或抛错都算超时，后续执行独立计时。"""
    clock = FakeClock()

    class SlowTool(FakeTool):
        """模拟同步阻塞工具。"""

        def execute(self, arguments: dict[str, Any]) -> str:
            """只让支付查询恰好耗尽默认的 30 秒。"""
            if arguments["service"] == "payment":
                clock.now += 30
            return super().execute(arguments)

    tool = SlowTool({"payment": late, "order": "OK"})
    stats = ExecutionStats()
    executor = ToolExecutor(ToolRegistry([tool]), stats, clock=clock)
    result = executor.execute(log_call("slow", service="payment"))
    assert result.tool_call_id == "slow" and result.error_code == "tool_timeout"
    assert result.result is None and "private-marker" not in result.model_dump_json()
    assert executor.execute(log_call("fast", service="order")).result == "OK"
    assert stats.tool_execution_count == len(tool.calls) == 2


def test_timeout_aware_tool_uses_registered_timeout_after_validation() -> None:
    """超时使用注册时的快照，计时排除参数校验，超时感知工具同样丢弃迟到结果。"""
    clock = FakeClock()
    received = []

    class SlowQuery(LogQuery):
        """模拟工具调用前耗时较长的校验。"""

        @field_validator("service")
        @classmethod
        def validate_service(cls, value: str) -> str:
            """推进时钟，校验用时超过工具自身时限。"""
            clock.now += 10
            return value

    class TimedTool(FakeTool):
        """记录传给底层 I/O 的超时设置。"""

        parameters = SlowQuery
        timeout_seconds = 2.5

        def execute_with_timeout(self, arguments: dict[str, Any], *, timeout_seconds: float) -> str:
            """模拟两次不同耗时的查询。"""
            received.append(timeout_seconds)
            clock.now += 2 if arguments["service"] == "order" else 3
            return self.execute(arguments)

    tool = TimedTool({"order": "OK", "payment": "late"})
    registry = ToolRegistry([tool])
    tool.timeout_seconds = 60.0
    stats = ExecutionStats()
    executor = ToolExecutor(registry=registry, stats=stats, clock=clock)
    assert executor.execute(log_call("fast", service="order")).result == "OK"
    late = executor.execute(log_call("slow", service="payment"))
    assert late.error_code == "tool_timeout" and late.result is None
    assert received == [2.5, 2.5]
    assert stats.tool_call_count == stats.tool_execution_count == 2


def test_keyboard_interrupt_propagates() -> None:
    """用户中断必须交回调用方，不能转成普通工具错误。"""

    class InterruptedTool(FakeTool):
        """模拟用户在工具执行时中断。"""

        def execute(self, arguments: dict[str, Any]) -> str:
            """触发中断信号。"""
            raise KeyboardInterrupt

    stats = ExecutionStats()
    executor = ToolExecutor(ToolRegistry([InterruptedTool({})]), stats)
    with pytest.raises(KeyboardInterrupt):
        executor.execute(log_call("interrupt", service="order"))
    assert stats.tool_call_count == stats.tool_execution_count == 1
