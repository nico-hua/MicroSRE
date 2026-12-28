"""从单轮构建、内容变化和调用客户端三个入口核对上下文隔离。"""

from collections.abc import Sequence
from copy import deepcopy
from unittest.mock import Mock, patch

from microsre.agent.loop import AgentLoop
from microsre.agent.messages import Message, ToolCall, ToolResult
from microsre.agent.prompts import build_system_prompt
from microsre.agent.stats import TokenUsage
from microsre.config import AgentConfig
from microsre.context.budget import ContextBudget
from microsre.context.manager import ContextManager
from microsre.context.stats import estimate_context
from microsre.llm.exceptions import LLMConnectionError
from microsre.llm.openai_protocol import message_parameters
from microsre.tools.base import ToolDefinition, describe_tool
from microsre.tools.builtin.read_evidence import ReadEvidence
from microsre.tools.registry import ToolRegistry
from tests.fakes import FakeClock, FakeLLM, FakeTool


def _history() -> list[Message]:
    """构造带嵌套调用参数和结构化结果的完整历史。"""
    call = ToolCall(tool_call_id="x", name="fake_logs", arguments={"service": "order", "limit": 1})
    result = ToolResult(
        tool_call_id="x", status="success", result={"events": ["原始结果"], "duration": 0.0}
    )
    return [
        Message(role="user", content="查单"),
        Message(role="assistant", tool_calls=[call]),
        Message(role="tool", tool_result=result),
    ]


def test_initial_messages_build_prompt_once_per_input() -> None:
    """仅在接收输入时按当前轮数生成系统消息，同次调查的后续模型决策复用它。"""
    history = _history()
    original = deepcopy(history)
    with patch("microsre.context.manager.build_system_prompt", wraps=build_system_prompt) as build:
        manager = ContextManager()
        build.assert_not_called()
        messages = manager.build_initial_messages("  追问  ", max_steps=7, history=history)
        assert messages == [
            Message(role="system", content=build_system_prompt(7)),
            *original,
            Message(role="user", content="  追问  "),
        ]
        assert history == original
        first = manager.build(messages, [])
        second = manager.build([*messages, *_history()[1:]], [])
        assert first.messages[0] == second.messages[0] == messages[0]
        build.assert_called_once_with(7)


def test_context_and_request_copies_are_isolated() -> None:
    """输入快照、原始历史与重试请求三者的嵌套对象互不共享。"""
    history = _history()
    tools = [describe_tool(FakeTool({}))]
    original = deepcopy((history, tools))
    context = ContextManager().build(history, tools)
    sent, definitions = context.messages, context.tools
    assert (sent, definitions) == original
    sent[0].content = "被客户端改写"
    sent[1].tool_calls[0].arguments.clear()
    sent[2].tool_result.result["events"].clear()
    definitions[0]["parameters"]["properties"].clear()
    assert (history, tools) == original
    history[2].tool_result.result["events"].append("追加")
    tools[0]["parameters"].clear()
    assert (context.messages, context.tools) == original
    assert context.stats.budget is None and "原始结果" not in repr(context)


def test_append_only_history_reuses_estimates_without_reencoding() -> None:
    """等值副本也能命中缓存，检查实际序列化范围和估算次数。"""
    estimator = Mock()
    estimator.estimate.return_value = 10
    manager = ContextManager(
        token_estimator=estimator,
        config=AgentConfig(context_budget=ContextBudget(context_window=50)),
    )
    history = _history()
    tools = [describe_tool(FakeTool({}))]
    with patch("microsre.context.stats.message_parameters", wraps=message_parameters) as convert:
        initial = manager.build(history[:1], tools)
        complete = manager.build(deepcopy(history), deepcopy(tools))
        unchanged = manager.build(history, tools)
    assert [tuple(call.args[0]) for call in convert.call_args_list] == [
        tuple(history[:1]),
        tuple(history[1:]),
    ]
    assert estimator.estimate.call_count == 4
    assert initial.stats.estimated_input_tokens == 20
    assert complete.stats.estimated_input_tokens == unchanged.stats.estimated_input_tokens == 40
    assert unchanged.stats.budget.status == "warning"
    assert unchanged.stats.round_number == 3
    assert initial.stats.tool_result_tokens_by_name == {}
    assert complete.stats.tool_result_tokens_by_name == {"fake_logs": 10}

    manager.invalidate_cache()
    rebuilt = manager.build(history, tools)
    assert estimator.estimate.call_count == 8
    assert rebuilt.stats.round_number == 4
    assert rebuilt.stats.estimated_input_tokens == complete.stats.estimated_input_tokens
    assert rebuilt.stats.model_request_count == 0 and rebuilt.stats.usage == TokenUsage()


def test_replace_shorten_and_change_tools_reestimate_full_inputs() -> None:
    """相同长度的原地替换、嵌套修改、缩短历史和切换工具均重新估算。"""
    estimator = Mock()
    estimator.estimate.side_effect = len
    manager = ContextManager(token_estimator=estimator)
    history = _history()
    tools = [describe_tool(FakeTool({}))]

    def check(round_number: int) -> None:
        """每轮逐项对照没有缓存的首次估算，轮次应独立递增。"""
        estimator.estimate.reset_mock()
        actual = manager.build(history, tools).stats
        assert estimator.estimate.call_count == len(history) + bool(tools)
        fresh = estimate_context(history, tools, estimator, previous=None)
        assert actual.round_number == round_number
        assert actual.model_dump(exclude={"round_number"}) == fresh.model_dump(
            exclude={"round_number"}
        )

    check(1)
    history[0].content = "检查订单支付"
    check(2)
    # JSON 参数类型、键顺序均可能影响分词，即使 Python 字典比较认为相等。
    history[1].tool_calls[0].arguments["limit"] = True
    check(3)
    history[1].tool_calls[0].arguments = {"limit": True, "service": "order"}
    check(4)
    history[2].tool_result.result["events"].append("后续记录")
    check(5)
    # 两种零值在 JSON 中的符号不同，不能复用上次的输入长度。
    history[2].tool_result.result["duration"] = -0.0
    check(6)
    tools[0]["parameters"]["properties"]["limit"]["default"] = 100
    check(7)
    tools[0]["name"] = "another_tool"
    check(8)
    del history[1:]
    check(9)
    tools.clear()
    check(10)


def test_tool_result_completes_a_previous_partial_batch() -> None:
    """补齐上一批调用时全量转换，才能按原调用标识归属结果。"""
    history = _history()
    tools = [describe_tool(FakeTool({}))]
    manager = ContextManager()
    manager.build(history[:2], tools)
    row = manager.build(history, tools).stats
    fresh = ContextManager().build(history, tools).stats
    assert row.round_number == 2
    assert row.estimated_input_tokens == fresh.estimated_input_tokens
    assert row.tool_result_tokens_by_name == {"fake_logs": fresh.tool_result_tokens}


def test_changing_returned_stats_cannot_change_cached_counts() -> None:
    """对外的逐轮记录可由执行循环更新，不应影响下一轮的只读计数。"""
    history = _history()
    tools = [describe_tool(FakeTool({}))]
    manager = ContextManager()
    row = manager.build(history, tools).stats
    total = row.estimated_input_tokens
    row.user_tokens = 0
    row.tool_result_tokens_by_name.clear()
    again = manager.build(history, tools).stats
    assert again.estimated_input_tokens == total
    assert again.user_tokens > 0 and again.tool_result_tokens_by_name["fake_logs"] > 0


def test_retries_reuse_one_snapshot_and_runs_start_fresh() -> None:
    """同一轮客户端改写参数后抛出异常，重试仍得到原输入，下一次调查不继承统计。"""

    class EditingClient(FakeLLM):
        """在失败请求中改动收到的工具定义和历史。"""

        def chat(self, messages: Sequence[Message], tools: Sequence[ToolDefinition]) -> Message:
            """先记录发送时的副本，再模拟失败客户端的就地修改。"""
            try:
                return super().chat(messages, tools)
            except LLMConnectionError:
                messages[0].content = "改写"
                messages[-2].tool_calls.clear()
                messages[-1].tool_result.result = "改写"
                tools[0]["parameters"]["properties"].clear()
                raise

    clock = FakeClock()
    estimator = Mock()
    estimator.estimate.return_value = 10
    usage = TokenUsage(prompt_tokens=0, completion_tokens=1, total_tokens=1)
    answer = Message(role="assistant", content="完成", usage=usage)
    model = EditingClient(_history()[1], LLMConnectionError(), answer, answer)
    tool = FakeTool({"order": "OK"})
    agent = AgentLoop(
        model.with_retry_options(sleep=clock.sleep),
        registry=ToolRegistry([tool, ReadEvidence()]),
        context_manager=ContextManager(token_estimator=estimator),
        config=AgentConfig(
            context_budget=ContextBudget(context_window=60, reserved_output_tokens=10)
        ),
    )
    first = agent.run("查单")
    assert first.final_answer == "完成"
    assert model.histories[1] == model.histories[2] == first.messages[:-1]
    assert model.tools[1] == model.tools[2]
    definition, reader = model.tools[1]
    assert definition == describe_tool(tool) and reader["name"] == "read_evidence"
    assert first.messages[-2].tool_result.result == "OK" and len(tool.calls) == 1
    assert clock.waits == [1] and estimator.estimate.call_count == 5
    stats = first.stats
    assert (stats.model_call_count, stats.model_request_count, stats.retry_count) == (2, 3, 1)
    assert stats.cumulative_estimated_input_tokens == 80
    assert (stats.warning_rounds, stats.exceeded_rounds) == (1, 0)
    first_row, second_row = stats.context_rounds
    assert first_row.budget.usage_ratio == 0.6
    assert stats.peak_budget_round is second_row and second_row.budget.usage_ratio == 1
    assert second_row.usage == usage and not stats.usage_complete
    assert (second_row.model_request_count, second_row.retry_count) == (2, 1)

    agent.clear_session()
    second = agent.run("查单")
    assert estimator.estimate.call_count == 8
    assert second.stats.usage_complete and second.stats.usage == usage
    assert second.stats.peak_budget_round.round_number == 1
    assert (second.stats.warning_rounds, second.stats.exceeded_rounds) == (0, 0)
    assert len(first.stats.context_rounds) == 2
