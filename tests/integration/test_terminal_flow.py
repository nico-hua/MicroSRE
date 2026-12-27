"""用离线模型验证取证、终止工具和调查结果之间的完整交互。"""

import json
from collections.abc import Sequence
from pathlib import Path
from typing import Any

import httpx
import pytest

from microsre.agent.loop import AgentLoop
from microsre.agent.messages import AgentResult, Message, ToolCall
from microsre.context.budget import ContextBudget
from microsre.context.tokens import HeuristicTokenEstimator
from microsre.diagnosis.report import DiagnosisReport
from microsre.tools.loader import load_tool_registry
from microsre.tools.prometheus.client import PrometheusClient
from microsre.tools.prometheus.tools import QueryPrometheus
from microsre.tools.registry import ToolRegistry
from tests.fakes import BUILTIN_NAMES, FakeLLM, FakeTool

_TERMINALS = ["submit_report", "ask_user", "reply_to_user"]


def _request(call_id: str, name: str, **args: Any) -> Message:
    """构造一次助手决策，调用标识与工具名分开。"""
    call = ToolCall(tool_call_id=call_id, name=name, arguments=args)
    return Message(role="assistant", tool_calls=[call])


def _report(evidence_id: str | None = None) -> dict[str, Any]:
    """仅在拿到样本时报告抓取异常，尚不能判断服务是否停机。"""
    return {
        "assessment": "anomaly_detected" if evidence_id else "insufficient_evidence",
        "summary": "支付服务的指标抓取失败" if evidence_id else "缺少抓取样本",
        "affected_services": ["payment"] if evidence_id else [],
        "findings": (
            [{"description": "支付服务的 up 为零", "evidence_ids": [evidence_id]}]
            if evidence_id
            else []
        ),
        "hypotheses": [],
        "propagation": [],
        "pending_checks": ["核对支付服务的业务日志"],
        "recommendations": [],
    }


def _assert_terminal_error(
    result: AgentResult, *, executions: int, error_code: str = "invalid_arguments"
) -> None:
    """终止失败保留逐项错误，不能改用助手附言或再请求一次模型。"""
    assert result.stop_reason == "terminal_error"
    assert result.terminal_error and "private-marker" not in result.model_dump_json()
    assert result.report is result.clarification is result.final_answer is None
    assert result.model_call_count == result.stats.model_request_count == 1
    assert result.stats.tool_execution_count == executions
    assert not result.evidence_index
    _, _, decision, *feedback = result.messages
    assert result.tool_call_count == len(decision.tool_calls) == len(feedback)
    for call, message in zip(decision.tool_calls, feedback, strict=True):
        item = message.tool_result
        assert item and item.tool_call_id == call.tool_call_id and item.status == "error"
        assert item.error_code == error_code
        assert item.evidence_id is None and "private-marker" not in item.model_dump_json()


def test_last_round_submits_report_from_current_evidence_only() -> None:
    """先查样本再回读快照，末轮正常提交，同一报告在新调查中失去引用依据。"""
    paths: list[str] = []
    sample = {"metric": {"job": "payment"}, "value": [1767225600, "0"]}

    def respond(request: httpx.Request) -> httpx.Response:
        """只模拟 Prometheus 的即时查询响应。"""
        paths.append(request.url.path)
        data = {"resultType": "vector", "result": [sample]}
        return httpx.Response(200, json={"status": "success", "data": data})

    def read_snapshot(history: Sequence[Message]) -> Message:
        """只按模型看到的查询结果编号回读。"""
        query = history[-1].tool_result
        assert query and query.tool_call_id == "query" and query.evidence_id == "E001"
        return _request("read", "read_evidence", evidence_id=query.evidence_id)

    def submit(history: Sequence[Message]) -> Message:
        """核对回读页的实际样本，并引用原始证据编号。"""
        page = history[-1].tool_result
        assert page and page.tool_call_id == "read" and page.evidence_id is None
        assert isinstance(page.result, dict) and page.result["data"] == [sample]
        assert page.result["evidence_id"] == "E001"
        return _request("submit", "submit_report", **_report(page.result["evidence_id"]))

    model = FakeLLM(
        _request(
            "query", "query_prometheus", query='up{job="payment"}', time="2026-01-01T00:00:00Z"
        ),
        read_snapshot,
        submit,
        _request("stale", "submit_report", **_report("E001")),
    )
    with PrometheusClient("https://prom.invalid", transport=httpx.MockTransport(respond)) as client:
        registry = ToolRegistry([QueryPrometheus(client)], evidence_enabled=True)
        agent = AgentLoop(model, registry=registry, terminal_tools_enabled=True, max_steps=3)
        result = agent.run("核对支付指标的抓取状态。")
        following = agent.run("重新调查。")

    assert paths == ["/api/v1/query"]
    assert registry.list_names() == ["query_prometheus"]
    names = ["query_prometheus", *_TERMINALS, "read_evidence"]
    assert [item["name"] for item in model.tools[0]] == names
    assert model.tools == [model.tools[0]] * 4
    assert result.stop_reason == "submit_report"
    assert result.report == DiagnosisReport.model_validate(_report("E001"))
    assert result.final_answer is result.clarification is result.terminal_error is None
    assert result.model_call_count == result.stats.model_request_count == 3
    assert result.tool_call_count == result.stats.tool_execution_count == 3
    assert model.histories[2] == result.messages[:-2]
    done = result.messages[-1].tool_result
    assert done and done.tool_call_id == "submit" and done.status == "success"
    assert done.evidence_id is None and done.result == _report("E001")
    (entry,) = result.evidence_index
    assert entry["evidence_id"] == "E001" and entry["round_number"] == 1
    snapshot = result.get_evidence(entry["evidence_id"])
    assert snapshot and isinstance(snapshot.result, dict) and snapshot.result["data"] == [sample]
    assert set(result.stats.context_rounds[-1].tool_result_tokens_by_name) == {
        "query_prometheus",
        "read_evidence",
    }
    _assert_terminal_error(following, executions=1)
    assert following.get_evidence("E001") is None


def test_insufficient_evidence_report_without_store() -> None:
    """未开启取证时，允许提交无引用且写明下一步核实方法的报告。"""
    model = FakeLLM(_request("pending", "submit_report", **_report()))
    result = AgentLoop(model).run("支付有问题吗？")
    assert result.stop_reason == "submit_report"
    assert result.report == DiagnosisReport.model_validate(_report())
    assert result.tool_call_count == result.stats.tool_execution_count == 1
    assert not result.evidence_index


def test_plain_answer_with_terminal_definitions_in_budget() -> None:
    """启用后仍能直接回答，按首轮实际发送的提示词和工具定义核对预算。"""
    model = FakeLLM(Message(role="assistant", content="请提供调查窗口。"))
    result = AgentLoop(model, context_budget=ContextBudget(context_window=8192)).run(
        "还需要哪些信息？"
    )
    assert result.stop_reason == "final_answer" and result.final_answer == "请提供调查窗口。"
    assert result.tool_call_count == 0
    system, user = model.histories[0]
    assert system.role == "system" and system.content and user.role == "user"
    assert all(name in system.content for name in _TERMINALS)
    assert [item["name"] for item in model.tools[0]] == BUILTIN_NAMES
    definitions = [{"type": "function", "function": item} for item in model.tools[0]]
    encoded = json.dumps(definitions, ensure_ascii=False, separators=(",", ":"))
    (row,) = result.stats.context_rounds
    assert row.tool_count == 4 and row.system_tokens > 0
    assert row.tool_definition_tokens == HeuristicTokenEstimator().estimate(encoded)
    assert row.budget and row.budget.estimated_input_tokens == (
        row.system_tokens + row.user_tokens + row.tool_definition_tokens
    )


def test_prompt_matches_selected_builtins(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """只选一项终止工具时不引导模型使用不存在的终止方式。"""
    monkeypatch.chdir(tmp_path)
    (tmp_path / "tools.toml").write_text('[tools]\nbuiltin = ["ask_user"]', encoding="utf-8")
    model = FakeLLM(
        _request("scope", "ask_user", question="核对哪一侧？", options=["上游", "下游"])
    )
    with load_tool_registry() as registry:
        result = AgentLoop(model, registry=registry).run("调查服务")
    assert result.stop_reason == "ask_user"
    assert [item["name"] for item in model.tools[0]] == ["ask_user"]
    prompt = model.histories[0][0].content
    assert prompt and "ask_user" in prompt and "submit_report" not in prompt
    assert "reply_to_user" not in prompt and "read_evidence" not in prompt
    assert "最后一轮" in prompt and "单独调用" in prompt


def test_clarification_and_reply_use_clean_tool_outputs() -> None:
    """澄清与答复均使用脱敏后的工具结果，保留各自的停止原因和调用配对。"""
    ask = _request(
        "clarify",
        "ask_user",
        question=" 核对哪个服务？ ",
        options=["支付", "订单 "],
    )
    reply = _request("answer", "reply_to_user", message=" 查询完成 token=private-marker")
    model = FakeLLM(ask, reply)
    agent = AgentLoop(
        model, registry=ToolRegistry(evidence_enabled=True), terminal_tools_enabled=True
    )
    question = agent.run("帮我排查。")
    answer = agent.run("进展如何？")

    assert question.stop_reason == "ask_user"
    assert question.clarification and question.final_answer is None
    assert question.clarification.question == "核对哪个服务？"
    assert question.clarification.options == ["支付", "订单"]
    assert answer.stop_reason == "reply_to_user" and answer.clarification is None
    assert answer.final_answer == "查询完成 token=[已隐藏]"
    assert "private-marker" not in answer.model_dump_json()
    assert reply.tool_calls[0].arguments["message"] == " 查询完成 token=private-marker"
    for result, call_id, output in (
        (question, "clarify", question.clarification.model_dump()),
        (answer, "answer", answer.final_answer),
    ):
        assert result.report is result.terminal_error is None
        assert result.model_call_count == result.stats.model_request_count == 1
        assert result.tool_call_count == result.stats.tool_execution_count == 1
        item = result.messages[-1].tool_result
        assert item and item.status == "success" and item.tool_call_id == call_id
        assert item.result == output and item.evidence_id is None
        assert not result.evidence_index


@pytest.mark.parametrize(
    ("decision", "executions"),
    [
        (_request("invalid", "submit_report", summary="缺少字段"), 0),
        (_request("unknown", "submit_report", **(_report() | {"summary": "见 E404"})), 1),
        (_request("blank", "reply_to_user", message=" "), 0),
        (_request("unsafe", "ask_user", question="请提供密码", options=["是", "否"]), 0),
        # 额外字段名会进入 Pydantic 的错误路径，终止失败说明不能回显这段模型输入。
        (_request("extra", "reply_to_user", message="收到", **{"private-marker": 1}), 0),
    ],
    ids=["invalid-report", "unknown-reference", "invalid-reply", "unsafe-question", "unsafe-key"],
)
def test_terminal_failure_takes_precedence_over_last_step(
    decision: Message, executions: int
) -> None:
    """末轮拒绝不完整报告、正文中的未知引用或错误参数，不回退到附言。"""
    decision.content = "未确认的结论 private-marker"
    model = FakeLLM(decision)
    result = AgentLoop(model, terminal_tools_enabled=True, max_steps=1).run("诊断支付。")
    _assert_terminal_error(result, executions=executions)


@pytest.mark.parametrize(
    "first",
    [
        ToolCall(tool_call_id="z", name="fake_logs", arguments={"service": "payment"}),
        ToolCall(tool_call_id="z", name="submit_report", arguments=_report()),
    ],
    ids=["mixed", "multiple-terminals"],
)
def test_invalid_terminal_batch_rejects_every_call(first: ToolCall) -> None:
    """末项为终止工具时，前面的查询或另一个终止工具也不能先行执行。"""
    logs = FakeTool({"payment": "ok"})
    last = ToolCall(tool_call_id="a", name="reply_to_user", arguments={"message": "完成"})
    model = FakeLLM(Message(role="assistant", tool_calls=[first, last]))
    result = AgentLoop(model, [logs], terminal_tools_enabled=True).run("核对支付。")
    _assert_terminal_error(result, executions=0)
    assert not logs.calls and result.tool_call_count == 2


def test_terminal_execution_error_stops_without_exposing_exception(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """终止工具执行异常后不再请求模型，失败说明不能泄露原始异常。"""

    def fail(self: object, arguments: dict[str, Any]) -> None:
        """模拟已进入终止工具后发生的内部故障。"""
        raise RuntimeError("private-marker")

    monkeypatch.setattr("microsre.tools.builtin.reply_to_user.ReplyToUser.execute", fail)
    model = FakeLLM(_request("failed", "reply_to_user", message="已完成"))
    result = AgentLoop(model, terminal_tools_enabled=True).run("进展如何？")
    _assert_terminal_error(result, executions=1, error_code="execution_error")


def test_disabled_terminal_tools_are_unknown() -> None:
    """内部开关关闭终止工具时，未注册调用按普通错误回填并继续决策。"""
    model = FakeLLM(
        _request("unknown", "reply_to_user", message="不应采用"),
        Message(role="assistant", content="直接回答"),
    )
    result = AgentLoop(model, terminal_tools_enabled=False).run("普通问题")
    assert [[tool["name"] for tool in batch] for batch in model.tools] == [["get_current_time"]] * 2
    assert model.histories[0] == [Message(role="user", content="普通问题")]
    feedback = model.histories[1][-1].tool_result
    assert feedback and feedback.error_code == "unknown_tool"
    assert result.stop_reason == "final_answer" and result.final_answer == "直接回答"
    assert result.model_call_count == 2 and result.stats.tool_execution_count == 0
