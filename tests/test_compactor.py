"""离线核对整批裁剪、增量摘要、证据边界及两类模型请求的实际计量。"""

import json
from copy import deepcopy
from typing import Any

import pytest

from microsre.agent.loop import AgentLoop
from microsre.agent.messages import Message, ToolCall, ToolResult
from microsre.agent.stats import ExecutionStats, TokenUsage
from microsre.context.budget import ContextBudget
from microsre.context.compactor import HistoryCompactor
from microsre.context.manager import ContextManager
from microsre.context.stats import estimate_message_tokens
from microsre.diagnosis.evidence import EvidenceStore
from microsre.llm.exceptions import (
    ContextWindowExceededError,
    LLMAuthenticationError,
    LLMInvalidResponseError,
    LLMTimeoutError,
)
from microsre.llm.openai_protocol import message_parameters
from tests.fakes import FakeClock, FakeLLM, FakeTool


class SizedEstimator:
    """固定消息各占 1，摘要和工具定义各占 2，工具正文可指定大小。"""

    def estimate(self, text: str) -> int:
        """让裁剪边界只受测试指定的 Token 数影响。"""
        payload = json.loads(text)
        if isinstance(payload, list):
            return 2
        if payload["role"] == "tool":
            return json.loads(payload["content"])["result"]["cost"]
        if payload["role"] == "assistant" and (payload["content"] or "").startswith("历史调查数据"):
            return 2
        return 1


class LengthEstimator:
    """对分片与消息封装按实际序列化长度计量。"""

    def estimate(self, text: str) -> int:
        """固定每字符一单位。"""
        return len(text)


def _summary(text: str = "窗口内有报错", *ids: str, **overrides: Any) -> Message:
    """返回符合约定的摘要，支持覆盖个别字段模拟非法回复。"""
    body = {
        "findings": [{"text": text, "evidence_ids": list(ids)}],
        "hypotheses": [],
        "counter_evidence": [],
        "pending_checks": [],
    }
    return Message(role="assistant", content=json.dumps(body | overrides, ensure_ascii=False))


def _batch(
    index: int, cost: int, *, parallel: bool = False, eid: str | None = None
) -> list[Message]:
    """每批故意复用相同 ID，助手消息及全部结果合计 cost。"""
    calls = [ToolCall(tool_call_id="x", name="fake_logs", arguments={"service": str(index)})]
    if parallel:
        calls.append(ToolCall(tool_call_id="y", name="other"))
    return [
        Message(role="assistant", tool_calls=calls),
        *(
            Message(
                role="tool",
                tool_result=ToolResult(
                    tool_call_id=call.tool_call_id,
                    status="success",
                    result={"cost": cost - len(calls) if i == 0 else 1, "batch": index},
                    evidence_id=eid if i == 0 else None,
                ),
            )
            for i, call in enumerate(calls)
        ),
    ]


def _setup(
    llm: FakeLLM, *, window: int = 22, store: EvidenceStore | None = None, **kwargs: Any
) -> tuple[ContextManager, HistoryCompactor, ExecutionStats]:
    """默认历史预算 20、摘要上限 4、近期目标 8。"""
    budget = ContextBudget(context_window=window)
    stats = ExecutionStats()
    estimator = SizedEstimator()
    compactor = HistoryCompactor(
        llm=llm,
        token_estimator=estimator,
        budget=budget,
        stats=stats,
        evidence_store=store,
        summary_max_tokens=4,
        **kwargs,
    )
    manager = ContextManager(estimator, budget, history_compactor=compactor)
    return manager, compactor, stats


def _payload(model: FakeLLM, index: int = 0) -> dict[str, Any]:
    """验证历史只作为无工具请求中的数据传递。"""
    system, user = model.histories[index]
    assert (system.role, user.role) == ("system", "user")
    assert not user.tool_calls and not model.tools[index]
    return json.loads(user.content)


@pytest.mark.parametrize(
    "kwargs",
    [
        {"history_compaction_enabled": True},
        {"history_compaction_enabled": "true"},
        {"summary_max_tokens": False},
        {"summary_max_tokens": 0},
        *(
            {"recent_history_ratio": ratio}
            for ratio in (0.0, 1.0, -0.1, float("nan"), float("inf"), True)
        ),
    ],
)
def test_direct_options_validated(kwargs: dict[str, Any]) -> None:
    """直接使用 AgentLoop 时也检查开关、必需预算及数值边界。"""
    with pytest.raises(ValueError):
        AgentLoop(FakeLLM(), **kwargs)


def test_high_watermark_and_exact_suffix_budget() -> None:
    """恰好达到上限只预警。压缩后恰好容纳两批，其中一批包含并发调用。"""
    model = FakeLLM(_summary())
    manager, compactor, stats = _setup(model)
    history = manager.build_initial_messages("目标", "系统")
    assert manager.build(history, []).stats.budget.status == "normal"
    history.extend(_batch(1, 16) + _batch(2, 4, parallel=True))
    assert manager.build(history, []).stats.budget.usage_ratio == 1
    assert model.histories == []
    history.extend(_batch(3, 4))
    original = deepcopy(history)
    sent = manager.build(history, [])
    assert history == original
    assert compactor.summary_until == 4
    assert sent.messages[:2] == history[:2] and sent.messages[3:] == history[4:]
    assert sent.messages[2].role == "assistant" and "历史调查数据" in sent.messages[2].content
    assert len(message_parameters(sent.messages)) == sent.stats.message_count == 8
    assert sent.stats.summary_tokens == 2 and sent.stats.assistant_tokens == 2
    assert sent.stats.budget.estimated_input_tokens == 12
    assert _payload(model)["question"] == "目标"
    assert _payload(model)["previous_summary"] is None
    history.extend(_batch(4, 3))
    reused = manager.build(history, [])
    assert reused.messages[2] == sent.messages[2]
    assert reused.stats.estimated_input_tokens == 15
    assert stats.history_compaction_count == stats.summary_request_count == 1


@pytest.mark.parametrize(("last", "sent_count", "requests"), [(16, 6, 1), (18, 6, 1), (19, 3, 2)])
def test_latest_batch_uses_soft_target_and_hard_limit(
    last: int, sent_count: int, requests: int
) -> None:
    """最新大批次超过软目标时先保留，连同实际摘要放不下才追加覆盖。"""
    model = FakeLLM(_summary("早期"), _summary("全部"))
    manager, compactor, stats = _setup(model)
    history = (
        manager.build_initial_messages("问", "规则")
        + _batch(1, 10)
        + _batch(2, last, parallel=True)
    )
    sent = manager.build(history, [])
    assert len(sent.messages) == sent_count
    assert sent.stats.estimated_input_tokens <= 22
    assert stats.summary_request_count == requests and stats.history_compaction_count == 1
    assert compactor.summary_until == (4 if requests == 1 else 7)
    if requests == 2:
        assert [r["index"] for r in _payload(model, 1)["history"]] == [4, 5, 6]
        assert _payload(model, 1)["previous_summary"]["findings"][0]["text"] == "早期"
    else:
        assert sent.messages[-3:] == history[-3:]


@pytest.mark.parametrize(("ratio", "kept"), [(0.25, 1), (0.5, 2), (0.75, 3)])
def test_recent_ratio_keeps_longest_contiguous_suffix(ratio: float, kept: int) -> None:
    """相同窗口按配置分别保留 4、8、12 个近期 Token，覆盖的旧批次不再回填。"""
    model = FakeLLM(_summary())
    manager, compactor, _ = _setup(model, recent_history_ratio=ratio)
    history = manager.build_initial_messages("目标", "系统")
    for index in range(6):
        history.extend(_batch(index, 4))
    sent = manager.build(history, [])
    assert compactor.summary_until == len(history) - kept * 2
    assert sent.messages[3:] == history[-kept * 2 :]
    assert sent.stats.estimated_input_tokens == 4 + kept * 4


def test_incremental_coverage_and_prefix_invalidation() -> None:
    """新增内容只总结一次，已覆盖消息被替换时作废摘要，缩短历史时回到无摘要状态。"""
    model = FakeLLM(_summary("一"), _summary("二"), _summary("三"), _summary("重建"))
    manager, compactor, stats = _setup(model)
    history = manager.build_initial_messages("问", "规则")
    for i in range(3):
        history.extend(_batch(i, 21))
        sent = manager.build(history, [])
        payload = _payload(model, i)
        assert [r["index"] for r in payload["history"]] == [2 + i * 2, 3 + i * 2]
        assert payload["history"][1]["tool_name"] == "fake_logs"
        assert payload["history"][1]["result"]["batch"] == i
        if i:
            assert payload["previous_summary"]["findings"][0]["text"] == "一二"[i - 1]
        assert compactor.summary_until == len(history)
        assert sent.stats.round_number == i + 1
    manager.invalidate_cache()
    assert manager.build(history, []).messages == sent.messages
    assert stats.summary_request_count == 3
    history[2].tool_calls[0].arguments["service"] = "替换"
    manager.build(history, [])
    assert _payload(model, 3)["previous_summary"] is None
    assert _payload(model, 3)["history"][0]["tool_calls"][0]["arguments"]["service"] == "替换"
    assert manager.build(history[:2], []).messages == history[:2]
    assert compactor.summary is None and compactor.summary_until == 0


def test_failed_prefix_replacement_keeps_previous_summary_and_cache_consistent() -> None:
    """替换历史后摘要出错，原输入仍能安全复用已提交的那份摘要。"""
    model = FakeLLM(_summary(), _summary(findings=[]))
    manager, compactor, stats = _setup(model)
    history = manager.build_initial_messages("原问题", "规则") + _batch(1, 25)
    original = manager.build(history, [])
    summary = compactor.summary
    replacement = deepcopy(history)
    replacement[1].content = "另一个问题"
    with pytest.raises(ContextWindowExceededError):
        manager.build(replacement, [])
    assert _payload(model, 1)["previous_summary"] is None
    assert compactor.summary is summary and compactor.summary_until == 4
    assert manager.build(history, []).messages == original.messages
    manager.invalidate_cache()
    assert manager.build(history, []).messages == original.messages
    assert stats.history_compaction_count == 1 and stats.summary_request_count == 2


def test_summary_request_and_output_redact_sensitive_fields() -> None:
    """新增的摘要往返不能复制助手、参数或自定义工具中的明文凭据。"""
    model = FakeLLM(_summary("password=MARKER_04"))
    manager, _, _ = _setup(model)
    history = manager.build_initial_messages("问", "规则") + _batch(1, 21)
    history[2].content = "password=MARKER_01"
    history[2].tool_calls[0].arguments["token"] = "MARKER_02"
    history[3].tool_result.result["secret"] = "MARKER_03"
    sent = manager.build(history, [])
    assert "MARKER_" not in model.histories[0][1].content
    assert "MARKER_" not in sent.messages[2].content
    assert history[3].tool_result.result["secret"] == "MARKER_03"


def test_ineffective_or_malformed_summary_response_does_not_reach_main_model() -> None:
    """协议错误使用安全的本地错误通道，失败用量保留未知。"""
    model = FakeLLM(LLMInvalidResponseError("private-marker"))
    manager, compactor, stats = _setup(model)
    with pytest.raises(ContextWindowExceededError) as exc:
        manager.build(manager.build_initial_messages("问题") + _batch(1, 30), [])
    assert "private-marker" not in str(exc.value)
    assert stats.summary_request_count == 1 and not stats.usage_complete
    assert compactor.summary is None


def test_complete_records_batched_once_in_original_order() -> None:
    """多批请求只传上一版有效摘要，不丢失未处理的记录，也不重复发送原记录。"""
    model = FakeLLM(*[_summary(f"第{i}批") for i in range(12)])
    budget = ContextBudget(context_window=2400, reserved_output_tokens=400)
    stats = ExecutionStats()
    compactor = HistoryCompactor(
        llm=model,
        token_estimator=LengthEstimator(),
        budget=budget,
        stats=stats,
        summary_max_tokens=250,
        recent_history_ratio=0.1,
    )
    manager = ContextManager(history_compactor=compactor)
    history = manager.build_initial_messages("问题")
    for i in range(6):
        batch = _batch(i, 2)
        batch[1].tool_result.result = {"text": "记录" * 180}
        history.extend(batch)
    sent = manager.build(history, [])
    assert stats.history_compaction_count == 1 < stats.summary_request_count
    assert sent.stats.budget.input_budget_tokens == 2000
    assert sent.messages[-2:] == history[-2:]
    covered = []
    for i, request in enumerate(model.histories):
        batch = _payload(model, i)
        assert sum(estimate_message_tokens(request, LengthEstimator())) <= 2000
        if i:
            assert batch["previous_summary"]["findings"][0]["text"] == f"第{i - 1}批"
        covered.extend(r["index"] for r in batch["history"])
    assert covered == list(range(1, compactor.summary_until))


def test_changed_definitions_and_recent_suffix_do_not_resend_covered_history() -> None:
    """工具变化时按新定义计量，未被摘要覆盖的结果变化时只重估近期历史。"""
    model = FakeLLM(_summary(), _summary())
    manager, compactor, stats = _setup(model)
    history = manager.build_initial_messages("问", "规则") + _batch(1, 10) + _batch(2, 18)
    manager.build(history, [])
    history[-1].tool_result.result["cost"] = 16
    assert manager.build(history, []).stats.estimated_input_tokens == 21
    assert stats.summary_request_count == 1
    tools = [{"name": "fake_logs", "description": "查询", "parameters": {"type": "object"}}]
    result = manager.build(history, tools)
    assert result.stats.tool_definition_tokens == 2
    assert compactor.summary_until == len(history)
    assert [r["index"] for r in _payload(model, 1)["history"]] == [4, 5]


@pytest.mark.parametrize(
    "reply",
    [
        Message(role="assistant", content="非 JSON 机密正文"),
        Message(role="assistant", content="{}"),
        _summary(unknown="未定义字段"),
        _summary("  "),
        _summary(pending_checks=["\t"]),
        _summary(findings=[]),
        _summary(counter_evidence=[{"text": "反证", "evidence_ids": [], "other": 1}]),
        _summary(hypotheses=["结构错误"]),
        _summary("伪造", "E001"),
        _summary("无效", "E000"),
        _summary(pending_checks=["检查 E009"]),
        _batch(0, 3)[0],
    ],
)
def test_invalid_summary_never_replaces_history(reply: Message) -> None:
    """无法安全校验的摘要不允许提交，错误信息不得回显模型原文。"""
    model = FakeLLM(reply)
    manager, compactor, stats = _setup(model)
    history = manager.build_initial_messages("问", "规则") + _batch(1, 21)
    original = deepcopy(history)
    with pytest.raises(ContextWindowExceededError) as exc:
        manager.build(history, [])
    assert "机密正文" not in str(exc.value)
    assert history == original and compactor.summary is None
    assert stats.summary_request_count == 1 and not stats.summary_usage_complete
    assert stats.history_compaction_count == stats.model_call_count == 0


def test_summary_references_only_covered_evidence_and_commits_atomically() -> None:
    """当前证据库中存在但尚未覆盖的编号也不能引用，失败时留住上次有效边界。"""
    store = EvidenceStore()
    for i in range(1, 4):
        store.save(tool_name="fake_logs", tool_call_id="x", round_number=i, result={"batch": i})
    model = FakeLLM(
        _summary("已查", "E001"), _summary("越界", "E003"), _summary("增量", "E001", "E002")
    )
    manager, compactor, stats = _setup(model, store=store)
    history = manager.build_initial_messages("问", "规则") + _batch(1, 21, eid="E001")
    manager.build(history, [])
    first = compactor.summary
    history.extend(_batch(2, 20, eid="E002") + _batch(3, 7, eid="E003"))
    with pytest.raises(ContextWindowExceededError, match="证据"):
        manager.build(history, [])
    assert compactor.summary is first and compactor.summary_until == 4
    sent = manager.build(history, [])
    assert sent.stats.round_number == 2 and compactor.summary_until == 6
    assert stats.summary_request_count == 3 and stats.history_compaction_count == 2
    assert store.get("E001").result == {"batch": 1}


def test_large_record_is_fragmented_only_in_summary_input() -> None:
    """按实际封装检查每批输入，按序拼接超长片段后可以恢复原记录。"""
    estimator = LengthEstimator()
    budget = ContextBudget(context_window=2200, reserved_output_tokens=200, safety_margin=100)
    model = FakeLLM(*[_summary()] * 40)
    stats = ExecutionStats()
    store = EvidenceStore()
    payload = {"text": '日志"换行\n' * 700}
    eid = store.save(tool_name="fake_logs", tool_call_id="x", round_number=1, result=payload)
    compactor = HistoryCompactor(
        llm=model,
        token_estimator=estimator,
        budget=budget,
        stats=stats,
        evidence_store=store,
        summary_max_tokens=300,
    )
    manager = ContextManager(estimator, budget, history_compactor=compactor)
    history = manager.build_initial_messages("关联日志") + _batch(1, 2, eid=eid)
    history[-1].tool_result.result = payload
    sent = manager.build(history, [])
    assert stats.history_compaction_count == 1 and stats.summary_request_count > 2
    assert len(sent.messages) == 2 and sent.stats.summary_tokens <= 300
    assert history[-1].tool_result.result == store.get(eid).result == payload
    parts = []
    for i, messages in enumerate(model.histories):
        assert sum(estimate_message_tokens(messages, estimator)) <= 1800
        batch = _payload(model, i)
        assert bool(batch["previous_summary"]) == bool(i)
        (record,) = batch["history"]
        if i == 0:
            assert record["role"] == "assistant" and record["index"] == 1
            continue
        assert record["role"] == "tool" and record["index"] == 2
        assert record["tool_name"] == "fake_logs" and record["evidence_id"] == eid
        assert record["fragment_index"] == i - 1
        assert record["last_fragment"] == (i == len(model.histories) - 1)
        parts.append(record["fragment"])
    assert json.loads("".join(parts))["result"] == payload


@pytest.mark.parametrize("error", [LLMTimeoutError, LLMAuthenticationError])
def test_failed_summary_request_preserves_error_and_usage(error: type[Exception]) -> None:
    """重试耗尽或认证失败时保留模型错误分类，主模型轮次保持独立。"""
    clock = FakeClock()
    model = FakeLLM(error(), error(), error(), sleep=clock.sleep)
    manager, compactor, stats = _setup(model)
    with pytest.raises(error):
        manager.build(manager.build_initial_messages("问") + _batch(1, 30), [])
    assert stats.summary_request_count == (3 if error is LLMTimeoutError else 1)
    assert stats.summary_retry_count == len(clock.waits) == stats.summary_request_count - 1
    assert stats.retry_count == stats.model_request_count == 0
    assert not stats.usage_complete and not stats.summary_usage_complete
    assert stats.usage.total_tokens is None and compactor.summary is None


def test_no_space_or_invalid_batch_fails_before_summary_request() -> None:
    """固定输入超限、摘要空间不足和无法配对的历史都不能跳过或发给主模型。"""
    for window, suffix in [
        (1, []),
        (5, _batch(1, 4)),
        (22, _batch(1, 24)[1:]),
        (22, _batch(1, 24) + _batch(2, 2)[:1]),
    ]:
        manager, _, _ = _setup(FakeLLM(), window=window)
        with pytest.raises(ContextWindowExceededError):
            manager.build(manager.build_initial_messages("问", "系统") + suffix, [])


def test_summary_prompt_and_question_must_fit_before_request() -> None:
    """剩余容量连请求封装都装不下时拒绝摘要，不能逐字向模型发送。"""
    estimator = LengthEstimator()
    budget = ContextBudget(context_window=360)
    compactor = HistoryCompactor(
        llm=FakeLLM(), token_estimator=estimator, budget=budget, stats=ExecutionStats()
    )
    manager = ContextManager(estimator, budget, history_compactor=compactor)
    history = manager.build_initial_messages("问题" * 50) + _batch(1, 2)
    history[-1].tool_result.result = "x" * 2000
    with pytest.raises(ContextWindowExceededError, match="无法容纳"):
        manager.build(history, [])


def test_summary_message_envelope_must_fit_dynamic_budget() -> None:
    """小窗口下摘要上限动态降为 1，封装后实际占 2，即使有效也不能提交。"""
    reply = _summary()
    reply.usage = TokenUsage(prompt_tokens=3, completion_tokens=0, total_tokens=3)
    manager, compactor, stats = _setup(FakeLLM(reply), window=9)
    with pytest.raises(ContextWindowExceededError, match="预留"):
        manager.build(manager.build_initial_messages("问", "系统") + _batch(1, 8), [])
    assert stats.summary_usage == stats.usage == reply.usage and stats.summary_usage_complete
    assert compactor.summary is None


def test_agent_history_is_isolated_and_summary_retries_do_not_replay_tools() -> None:
    """同一客户端分两次调查，无证据、无单条压缩时也能生成独立摘要。"""
    clock = FakeClock()
    tool = FakeTool({"order": "消息" * 900})
    invoke = Message(
        role="assistant",
        tool_calls=[ToolCall(tool_call_id="x", name=tool.name, arguments={"service": "order"})],
    )
    answer = Message(role="assistant", content="完成")
    summary = _summary()
    summary.usage = TokenUsage(prompt_tokens=1, completion_tokens=2)
    model = FakeLLM(*([invoke, LLMTimeoutError(), summary, answer] * 2), sleep=clock.sleep)
    agent = AgentLoop(
        model,
        [tool],
        system_prompt="说明" * 1100,
        context_budget=ContextBudget(context_window=4000),
        history_compaction_enabled=True,
        max_steps=2,
    )
    for i in range(2):
        result = agent.run(f"问题{i}")
        assert result.final_answer == "完成" and result.stop_reason == "final_answer"
        assert (
            len(result.messages) == 5
            and result.messages[3].tool_result.result == tool.logs["order"]
        )
        assert result.stats.summary_request_count == 2 and result.stats.summary_retry_count == 1
        assert result.stats.summary_usage == summary.usage and not result.stats.usage_complete
        assert result.stats.model_call_count == result.stats.model_request_count == 2
        assert result.stats.tool_execution_count == result.stats.history_compaction_count == 1
        assert _payload(model, 4 * i + 1)["previous_summary"] is None
        assert _payload(model, 4 * i + 2)["question"] == f"问题{i}"
    assert len(tool.calls) == 2 and clock.waits == [1, 1]
