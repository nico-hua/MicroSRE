"""验证工具注册、注册失败后的状态以及模型可见定义的隔离。"""

from unittest.mock import patch

import pytest
from pydantic import Field, RootModel

from microsre.agent.messages import Message, ToolCall, ToolResult
from microsre.agent.runner import AgentRunner
from microsre.config import AgentConfig
from microsre.diagnosis.evidence import EvidenceStore
from microsre.tools.base import DEFAULT_TOOL_TIMEOUT_SECONDS, describe_tool
from microsre.tools.builtin.read_evidence import ReadEvidence
from microsre.tools.builtin.reply_to_user import ReplyToUser
from microsre.tools.compression import ToolResultCompressor
from microsre.tools.registry import RegisteredTool, ToolRegistry, ToolRunState
from tests.fakes import (
    BUILTIN_NAMES,
    FakeClock,
    FakeLLM,
    FakeTool,
    LogQuery,
    make_agent,
    saved_messages,
)


def test_empty_registry_and_unknown_lookup() -> None:
    """空注册中心没有工具，查找不存在的名称不会创建记录。"""
    registry = ToolRegistry([])
    assert registry.get("missing") is None
    assert registry.list_names() == []
    assert registry.get_definitions() == []


def test_reader_and_report_share_only_the_supplied_store() -> None:
    """同一读证据和报告工具交替处理两组状态，记录、定义与注册顺序不变。"""
    registry = ToolRegistry()
    entries = [registry.get(name) for name in BUILTIN_NAMES]
    definitions = registry.get_definitions()
    first, second = ToolRunState(), ToolRunState()
    eid = first.evidence_store.save(
        tool_name="query_loki", tool_call_id="logs", round_number=1, result={"data": ["A"]}
    )
    read = ToolCall(name="read_evidence", tool_call_id="read", arguments={"evidence_id": eid})
    report = ToolCall(
        name="submit_report",
        tool_call_id="report",
        arguments={
            "assessment": "anomaly_detected",
            "summary": "异常",
            "affected_services": [],
            "findings": [{"description": "异常", "evidence_ids": [eid]}],
            "hypotheses": [],
            "propagation": [],
            "pending_checks": [],
            "recommendations": [],
        },
    )
    assert registry.execute(read, state=first).result["data"] == ["A"]
    assert registry.execute(report, state=second).error_code == "invalid_arguments"
    assert registry.execute(read, state=second).error_code == "invalid_arguments"
    assert registry.execute(report, state=first).status == "success"
    second.evidence_store.save(
        tool_name="query_loki", tool_call_id="x", round_number=1, result=["B"]
    )
    assert registry.execute(read, state=second).result["data"] == ["B"]
    assert registry.execute(read, state=first).result["data"] == ["A"]
    assert registry.list_names() == BUILTIN_NAMES and registry.get_definitions() == definitions
    assert all(
        registry.get(name) is entry for name, entry in zip(BUILTIN_NAMES, entries, strict=True)
    )
    alias = ReadEvidence()
    alias.name = "other_reader"
    with pytest.raises(ValueError, match="不能更改注册名称"):
        ToolRegistry([alias])


def test_terminal_registration_is_local_and_metadata_is_private() -> None:
    """默认清单保留终止标志，模型和外部工具只能看到参数定义。"""
    base = ToolRegistry()
    custom = ToolRegistry([ReadEvidence()])
    assert base.list_names() == BUILTIN_NAMES
    assert custom.list_names() == ["read_evidence"] and not custom.get("read_evidence").terminal
    for name in ("submit_report", "ask_user", "reply_to_user"):
        entry = base.get(name)
        assert entry and entry.terminal and not entry.provides_evidence
        assert "terminal" not in entry.definition
    assert "evidence_store" not in str(base.get_definitions())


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
    result = make_agent(
        model,
        registry=base,
        config=AgentConfig(),
    ).run("核对订单")
    assert result.stop_reason == "final_answer"
    with pytest.raises(ValueError, match=f"工具名称重复：{name}"):
        ToolRegistry().register(tool)
    assert base.list_names() == [name]


def test_rejected_batch_cannot_consume_a_duplicate_slot_or_save_evidence() -> None:
    """非法批次不触碰普通工具的参数校验、执行和连续判重状态。"""
    tool = FakeTool({"order": "OK"})
    registry = ToolRegistry([tool, ReplyToUser()])
    state = ToolRunState()
    query = ToolCall(tool_call_id="q", name=tool.name, arguments={"service": "order"})
    end = ToolCall(tool_call_id="end", name="reply_to_user", arguments={"message": "完成"})
    with patch.object(registry, "_prepare", side_effect=AssertionError) as prepare:
        action, batch = registry.execute_for_step([query, end], round_number=1, state=state)
        direct = registry.execute_batch([query, end], state=state)
        prepare.assert_not_called()
    assert action == "reply_to_user" and direct == batch
    assert [result.tool_call_id for result in batch] == ["q", "end"]
    assert [result.error_code for result in batch] == ["invalid_arguments"] * 2
    assert state.evidence_store is not None and state.evidence_store.ids() == set()
    assert not tool.calls
    assert [registry.execute(query, state=state).error_code for _ in range(4)] == [
        None,
        None,
        None,
        "duplicate_call",
    ]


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
    registry = ToolRegistry([source, other])
    state = ToolRunState()
    calls = [
        ToolCall(tool_call_id="a", name=source.name, arguments={"service": "order"}),
        ToolCall(tool_call_id="b", name=source.name, arguments={"service": "payment"}),
        ToolCall(tool_call_id="c", name=other.name, arguments={"service": "order"}),
    ]
    assert registry.execute_batch(calls[:1])[0].evidence_id is None
    first_action, first = registry.execute_for_step(calls, round_number=2, state=state)
    last_action, last = registry.execute_for_step(calls[:1], round_number=3, state=state)
    assert first_action is last_action is None
    assert [item.tool_call_id for item in first] == ["a", "b", "c"]
    assert [item.error_code for item in first] == [None, "tool_timeout", None]
    ids = [item.evidence_id for item in first + last]
    if enabled:
        assert ids == ["E001", None, None, "E002"]
        assert state.evidence_store is not None
        assert [row["round_number"] for row in state.evidence_store.index()] == [2, 3]
    else:
        assert ids == [None] * 4 and state.evidence_store.index() == []


@pytest.mark.parametrize("ids", [("a",), ("a", "b", "c"), ("b", "a"), ("a", "a")])
def test_step_checks_entire_batch_before_saving(ids: tuple[str, ...]) -> None:
    """结果数量或配对异常时，即使首条匹配也不能先写入证据。"""
    tool = FakeTool({})
    tool.provides_evidence = True
    registry = ToolRegistry([tool])
    state = ToolRunState()
    calls = [ToolCall(tool_call_id=i, name=tool.name) for i in ("a", "b")]
    replies = [ToolResult(tool_call_id=i, status="success", result="OK") for i in ids]
    with patch.object(registry, "_execute_batch", return_value=(None, replies)) as batch:
        with pytest.raises(ValueError, match="不匹配"):
            registry.execute_for_step(calls, round_number=1, state=state)
        batch.assert_called_once_with(calls, state=state)
    assert state.evidence_store is not None and state.evidence_store.index() == []
    assert all(reply.evidence_id is None for reply in replies)


def test_invalid_step_metadata_is_rejected_before_execution() -> None:
    """无效轮次和同批重复标识不能触发外部查询。"""
    registry = ToolRegistry()
    state = ToolRunState()
    call = ToolCall(tool_call_id="a", name="lookup")
    with pytest.raises(ValueError, match="round_number"):
        registry.execute_for_step([call], round_number=0, state=state)
    with pytest.raises(ValueError, match="重复"):
        registry.execute_for_step([call, call], round_number=1, state=state)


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
        agent = make_agent(
            llm,
            registry=registry,
            config=AgentConfig(max_steps=1),
        )
        first = agent.run("第一次")
        first_history = saved_messages()
        agent.clear_session()
        second = agent.run("第二次")
        build.assert_called_once()
    assert len(tool.calls) == 6
    assert first.stop_reason == second.stop_reason == "max_steps"
    for history in (first_history, saved_messages()):
        feedback = [m.tool_result for m in history if m.tool_result]
        assert [item.tool_call_id for item in feedback] == ["0", "1", "2", "3"]
        assert [item.error_code for item in feedback] == [None, None, None, "duplicate_call"]
    assert llm.tools[0] == llm.tools[1] == registry.get_definitions()


def test_clocks_are_fixed_at_registry_construction() -> None:
    """注册时注入固定时钟。交错执行两组工具时只有第一个时钟走到超时。"""
    first_clock, second_clock = FakeClock(), FakeClock()

    class SlowLog(FakeTool):
        """仅推进第一项调查使用的时钟。"""

        def execute(self, arguments: dict[str, object]) -> str:
            """模拟查询耗尽默认超时。"""
            first_clock.sleep(30)
            return "OK"

    tool = SlowLog({})
    first = ToolRegistry([tool], clock=first_clock)
    second = ToolRegistry([tool], clock=second_clock)
    call = ToolCall(tool_call_id="a", name="fake_logs", arguments={"service": "order"})
    assert first.execute(call).error_code == "tool_timeout"
    assert second.execute(call).result == "OK"
    assert first.execute(call).error_code == "tool_timeout"


def test_runner_requires_preconfigured_registry() -> None:
    """只接收预先装配的注册器，不能省略或用原来的列表代替。"""
    model = FakeLLM()
    with pytest.raises(TypeError, match="registry"):
        AgentRunner(llm=model)
    with pytest.raises(TypeError, match="tools"):
        AgentRunner(llm=model, tools=[])
    assert not model.histories


def test_run_reuses_preconfigured_registry_without_registering_tools() -> None:
    """执行时只绑定会话状态，工具集合及顺序与加载结果一致。"""
    registry = ToolRegistry([ReplyToUser(), FakeTool({}), ReadEvidence()])
    model = FakeLLM(Message(role="assistant", content="完成"))
    with patch.object(ToolRegistry, "register", side_effect=AssertionError("重复注册")):
        make_agent(
            model,
            registry=registry,
            config=AgentConfig(),
        ).run("调查")
    assert model.tools == [registry.get_definitions()]
    assert not hasattr(registry, "evidence_store")


@pytest.mark.parametrize("reader,broken", [(False, False), (True, False), (True, True)])
def test_step_saves_whole_batch_before_optional_compression(reader: bool, broken: bool) -> None:
    """先收齐整批快照。缺少回读工具或压缩器失败时，历史仍可使用原始结果。"""
    rows = [f"service_latency_{i}" for i in range(50)]
    payload = {"source": "prometheus", "metrics": rows, "count": len(rows), "truncated": True}
    source = FakeTool({"order": payload, "payment": payload}, name="list_metrics")
    source.provides_evidence = True
    state = ToolRunState()
    compressor = ToolResultCompressor(1)
    original = compressor.compress

    def compress(name: str, result: ToolResult, store: EvidenceStore) -> ToolResult:
        """压缩首条时第二条记录也必须已经入库。"""
        assert store is state.evidence_store
        assert store.ids() == {"E001", "E002"}
        if broken:
            raise RuntimeError("private-marker")
        return original(name, result, store)

    registry = ToolRegistry([source, ReadEvidence()] if reader else [source], compressor=compressor)
    calls = [
        ToolCall(name=source.name, tool_call_id=service, arguments={"service": service})
        for service in ("order", "payment")
    ]
    with patch.object(compressor, "compress", side_effect=compress) as invoke:
        action, results = registry.execute_for_step(calls, round_number=2, state=state)
        assert action is None
        assert invoke.call_count == (2 if reader else 0)
    assert [r.evidence_id for r in results] == ["E001", "E002"]
    for result in results:
        assert state.evidence_store.get(result.evidence_id).result == payload
        if reader and not broken:
            assert result.result["compressed"] and result.result["truncated"]
            assert result.result["shown_count"] < len(rows)
        else:
            assert result.result == payload
    action, missing = registry.execute_for_step(
        [ToolCall(name="missing", tool_call_id="x")], round_number=3, state=state
    )
    assert action is None and missing[0].error_code == "unknown_tool"
    assert len(state.evidence_store.index()) == 2


def test_external_tool_cannot_request_evidence_store() -> None:
    """伪造受信名称、属性或调用参数均不能获得证据库或终止权限。"""

    class Impostor(FakeTool):
        """即使自称支持注入，仍按普通工具调用。"""

        def execute_with_evidence(self, arguments: dict, *, evidence_store: EvidenceStore) -> str:
            """该方法不允许被注册器调用。"""
            raise AssertionError("越权执行")

    tool = Impostor({"order": "ok"}, name="submit_report")
    registry = ToolRegistry([tool])
    state = ToolRunState()
    state.evidence_store.save(
        tool_name="query_loki", tool_call_id="q", round_number=1, result="private-marker"
    )
    call = ToolCall(name=tool.name, tool_call_id="x", arguments={"service": "order"})
    forged = call.model_copy(update={"arguments": {"service": "order", "evidence_store": "E001"}})
    assert registry.execute(call, state=state).result == "ok"
    assert registry.execute(forged, state=state).error_code == "invalid_arguments"
    assert registry.terminal_action([call]) is None and len(tool.calls) == 1
