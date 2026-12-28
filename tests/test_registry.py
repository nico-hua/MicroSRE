"""验证工具注册、注册失败后的状态以及模型可见定义的隔离。"""

from unittest.mock import patch

import pytest
from pydantic import Field, RootModel

from microsre.agent.loop import AgentLoop
from microsre.agent.messages import Message, ToolCall, ToolResult
from microsre.agent.stats import ExecutionStats
from microsre.config import AgentConfig
from microsre.context.manager import ContextManager
from microsre.tools.base import DEFAULT_TOOL_TIMEOUT_SECONDS, describe_tool
from microsre.tools.builtin.read_evidence import ReadEvidence
from microsre.tools.builtin.reply_to_user import ReplyToUser
from microsre.tools.registry import RegisteredTool, ToolRegistry
from tests.fakes import BUILTIN_NAMES, FakeClock, FakeLLM, FakeTool, LogQuery


def test_empty_registry_and_unknown_lookup() -> None:
    """空注册中心没有工具，查找不存在的名称不会创建记录。"""
    registry = ToolRegistry([])
    assert registry.get("missing") is None
    assert registry.list_names() == []
    assert registry.get_definitions() == []


def test_builtin_reader_preserves_position_and_rebinds_only_its_store() -> None:
    """清单可先注册读取工具，派生会话时保留位置，不向其他执行泄露快照。"""
    base = ToolRegistry([ReadEvidence(), ReplyToUser()])
    first = base.for_run(ExecutionStats())
    second = first.for_run(ExecutionStats())
    assert first.list_names() == second.list_names() == ["read_evidence", "reply_to_user"]
    assert first.get_definitions() == second.get_definitions() == base.get_definitions()
    assert not first.get("read_evidence").terminal
    assert first.evidence_store is not None and base.evidence_store is None
    eid = first.evidence_store.save(
        tool_name="query_loki", tool_call_id="logs", round_number=1, result={"data": ["A"]}
    )
    call = ToolCall(name="read_evidence", tool_call_id="read", arguments={"evidence_id": eid})
    assert first.execute(call).result["data"] == ["A"]
    assert second.execute(call).error_code == base.execute(call).error_code == "invalid_arguments"
    alias = ReadEvidence(first.evidence_store)
    alias.name = "other_reader"
    with pytest.raises(ValueError, match="不能更改注册名称"):
        ToolRegistry([alias])


def test_terminal_registration_is_local_to_one_investigation() -> None:
    """默认清单在派生调查时保留原顺序，报告必须绑定新库，自定义清单按实际注册项执行。"""
    base = ToolRegistry()
    first = base.for_run(ExecutionStats())
    second = first.for_run(ExecutionStats())
    custom = ToolRegistry([ReadEvidence()]).for_run(ExecutionStats())
    assert base.list_names() == BUILTIN_NAMES
    assert first.list_names() == second.list_names() == BUILTIN_NAMES
    assert custom.list_names() == ["read_evidence"] and custom.terminal_actions == ()
    assert first.evidence_store is not None and second.evidence_store is not None
    assert first.evidence_store is not second.evidence_store
    for name in ("submit_report", "ask_user", "reply_to_user"):
        old, new = first.get(name), second.get(name)
        assert old and new
        if name == "submit_report":
            assert old.tool is not new.tool
        assert old.terminal and new.terminal and not new.provides_evidence
        assert new.definition == old.definition and "terminal" not in new.definition


@pytest.mark.parametrize("name", ["submit_report", "ask_user", "reply_to_user"])
def test_ordinary_tool_cannot_claim_a_terminal_action(name: str) -> None:
    """即便名称和属性都与终止工具相同，普通工具仍须继续决策，启用时则拒绝重名。"""

    class Impostor(FakeTool):
        """模拟带有未经授权的本地属性的普通工具。"""

        terminal = True

    tool = Impostor({"order": "OK"}, name=name)
    base = ToolRegistry([tool])
    call = ToolCall(tool_call_id="fake", name=name, arguments={"service": "order"})
    assert base.terminal_action([call]) is None
    model = FakeLLM(
        Message(role="assistant", tool_calls=[call]),
        Message(role="assistant", content="已确认"),
    )
    result = AgentLoop(
        model, registry=base, config=AgentConfig(), context_manager=ContextManager()
    ).run("核对订单")
    assert result.stop_reason == "final_answer" and result.model_call_count == 2
    with pytest.raises(ValueError, match=f"工具名称重复：{name}"):
        ToolRegistry().register(tool)
    assert base.list_names() == [name]


def test_rejected_batch_cannot_consume_a_duplicate_slot_or_save_evidence() -> None:
    """非法批次不触碰普通工具的参数校验、执行和连续判重状态。"""
    tool = FakeTool({"order": "OK"})
    stats = ExecutionStats()
    registry = ToolRegistry([tool, ReplyToUser()]).for_run(stats)
    query = ToolCall(tool_call_id="q", name=tool.name, arguments={"service": "order"})
    end = ToolCall(tool_call_id="end", name="reply_to_user", arguments={"message": "完成"})
    with patch.object(registry, "_prepare", side_effect=AssertionError) as prepare:
        batch = registry.execute_for_step([query, end], round_number=1)
        prepare.assert_not_called()
    assert [result.error_code for result in batch] == ["invalid_arguments"] * 2
    assert registry.evidence_store is not None and registry.evidence_store.ids() == set()
    assert not tool.calls
    assert [registry.execute(query).error_code for _ in range(4)] == [
        None,
        None,
        None,
        "duplicate_call",
    ]
    assert stats.tool_call_count == 6 and stats.tool_execution_count == 3


def test_terminal_registration_rejects_renamed_implementation() -> None:
    """防止按错误的停止原因解释终止工具的结果。"""
    tool = ReplyToUser()
    tool.name = "ask_user"
    with pytest.raises(ValueError, match="不能更改注册名称"):
        ToolRegistry([tool])


@pytest.mark.parametrize("enabled", [False, True])
def test_step_records_only_eligible_results_in_the_given_round(enabled: bool) -> None:
    """同一调用标识可跨轮复用，证据轮次取自执行步骤，基础批处理不生成证据。"""
    source = FakeTool({"order": "OK", "payment": TimeoutError()})
    source.provides_evidence = enabled
    other = FakeTool({"order": "ignored"}, name="other")
    stats = ExecutionStats()
    registry = ToolRegistry([source, other]).for_run(stats)
    calls = [
        ToolCall(tool_call_id="a", name=source.name, arguments={"service": "order"}),
        ToolCall(tool_call_id="b", name=source.name, arguments={"service": "payment"}),
        ToolCall(tool_call_id="c", name=other.name, arguments={"service": "order"}),
    ]
    assert registry.execute_batch(calls[:1])[0].evidence_id is None
    first = registry.execute_for_step(calls, round_number=2)
    last = registry.execute_for_step(calls[:1], round_number=3)
    assert [item.tool_call_id for item in first] == ["a", "b", "c"]
    assert [item.error_code for item in first] == [None, "tool_timeout", None]
    assert stats.model_call_count == 0
    assert stats.tool_call_count == stats.tool_execution_count == 5
    ids = [item.evidence_id for item in first + last]
    if enabled:
        assert ids == ["E001", None, None, "E002"]
        assert registry.evidence_store is not None
        assert [row["round_number"] for row in registry.evidence_store.index()] == [2, 3]
    else:
        assert ids == [None] * 4 and registry.evidence_store.index() == []


@pytest.mark.parametrize("ids", [("a",), ("a", "b", "c"), ("b", "a"), ("a", "a")])
def test_step_checks_entire_batch_before_saving(ids: tuple[str, ...]) -> None:
    """结果数量或配对异常时，即使首条匹配也不能先写入证据。"""
    tool = FakeTool({})
    tool.provides_evidence = True
    registry = ToolRegistry([tool]).for_run(ExecutionStats())
    calls = [ToolCall(tool_call_id=i, name=tool.name) for i in ("a", "b")]
    replies = [ToolResult(tool_call_id=i, status="success", result="OK") for i in ids]
    with patch.object(registry, "execute_batch", return_value=replies) as batch:
        with pytest.raises(ValueError, match="不匹配"):
            registry.execute_for_step(calls, round_number=1)
        batch.assert_called_once_with(calls)
    assert registry.evidence_store is not None and registry.evidence_store.index() == []
    assert all(reply.evidence_id is None for reply in replies)


def test_invalid_step_metadata_is_rejected_before_execution() -> None:
    """无效轮次和同批重复标识不能触发外部查询。"""
    stats = ExecutionStats()
    registry = ToolRegistry().for_run(stats)
    call = ToolCall(tool_call_id="a", name="lookup")
    with pytest.raises(ValueError, match="round_number"):
        registry.execute_for_step([call], round_number=0)
    with pytest.raises(ValueError, match="重复"):
        registry.execute_for_step([call, call], round_number=1)
    assert stats.tool_call_count == 0


def test_register_keeps_instance_and_separates_execution_metadata() -> None:
    """注册保留原工具实例，默认超时只供本地执行使用。"""
    registry = ToolRegistry([])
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
    registry = ToolRegistry([])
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

    registry = ToolRegistry([])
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
        agent = AgentLoop(
            llm,
            registry=registry,
            config=AgentConfig(max_steps=1),
            context_manager=ContextManager(),
        )
        first = agent.run("第一次")
        agent.clear_session()
        second = agent.run("第二次")
        build.assert_called_once()
    assert len(tool.calls) == 6
    assert first.stats is not second.stats
    for result in (first, second):
        assert (result.stats.tool_call_count, result.stats.tool_execution_count) == (4, 3)
        feedback = [m.tool_result for m in result.messages if m.tool_result]
        assert [item.tool_call_id for item in feedback] == ["0", "1", "2", "3"]
        assert [item.error_code for item in feedback] == [None, None, None, "duplicate_call"]
    assert llm.tools[0] == llm.tools[1] == registry.for_run(ExecutionStats()).get_definitions()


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
    call = ToolCall(tool_call_id="a", name="fake_logs", arguments={"service": "order"})
    assert first.execute(call).error_code == "tool_timeout"
    assert second.execute(call).result == "OK"
    assert first.execute(call).error_code == "tool_timeout"
    assert first_stats.tool_call_count == first_stats.tool_execution_count == 2
    assert second_stats.tool_call_count == second_stats.tool_execution_count == 1


def test_loop_requires_preconfigured_registry() -> None:
    """只接收预先装配的注册器，不能省略或用原来的列表代替。"""
    model = FakeLLM()
    with pytest.raises(TypeError, match="registry"):
        AgentLoop(model, config=AgentConfig(), context_manager=ContextManager())
    with pytest.raises(TypeError, match="registry"):
        AgentLoop(model, [FakeTool({})], config=AgentConfig(), context_manager=ContextManager())
    with pytest.raises(TypeError, match="tools"):
        AgentLoop(
            model,
            registry=ToolRegistry(),
            tools=[],
            config=AgentConfig(),
            context_manager=ContextManager(),
        )
    assert not model.histories


def test_run_reuses_preconfigured_registry_without_registering_tools() -> None:
    """执行时只绑定会话状态，工具集合及顺序与加载结果一致。"""
    registry = ToolRegistry([ReplyToUser(), FakeTool({}), ReadEvidence()])
    model = FakeLLM(Message(role="assistant", content="完成"))
    with patch.object(ToolRegistry, "register", side_effect=AssertionError("重复注册")):
        AgentLoop(
            model, registry=registry, config=AgentConfig(), context_manager=ContextManager()
        ).run("调查")
    assert model.tools == [registry.get_definitions()]
    assert registry.evidence_store is None
