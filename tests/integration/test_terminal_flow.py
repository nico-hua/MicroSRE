"""用离线模型验证取证、终止工具和调查结果之间的完整交互。"""

import json
from collections.abc import Sequence
from pathlib import Path
from typing import Any

import httpx
import pytest

from microsre.agent.loop import AgentLoop
from microsre.agent.messages import AgentResult, Message, ToolCall
from microsre.agent.prompts import SYSTEM_PROMPT, build_system_prompt
from microsre.config import AgentConfig
from microsre.context.budget import ContextBudget
from microsre.context.manager import ContextManager
from microsre.context.tokens import HeuristicTokenEstimator
from microsre.diagnosis.report import DiagnosisReport
from microsre.session.manager import SessionManager
from microsre.tools.builtin import TERMINAL_TOOL_TYPES
from microsre.tools.builtin.current_time import GetCurrentTime
from microsre.tools.builtin.read_evidence import ReadEvidence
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


def _assert_rejected_at_limit(
    result: AgentResult, *, executions: int, error_code: str = "invalid_arguments"
) -> None:
    """终止失败保留逐项错误，不能改用助手附言或再请求一次模型。"""
    assert result.stop_reason == "max_steps"
    assert "private-marker" not in result.model_dump_json()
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
        registry = ToolRegistry(
            [QueryPrometheus(client), *(tool() for tool in TERMINAL_TOOL_TYPES), ReadEvidence()]
        )
        agent = AgentLoop(
            model,
            registry=registry,
            config=AgentConfig(max_steps=3),
            context_manager=ContextManager(),
        )
        result = agent.run("核对支付指标的抓取状态。")
        agent.clear_session()
        following = AgentLoop(
            model,
            registry=registry,
            config=AgentConfig(max_steps=1),
            context_manager=ContextManager(),
        ).run("重新调查。")

    assert paths == ["/api/v1/query"]
    names = ["query_prometheus", *_TERMINALS, "read_evidence"]
    assert registry.list_names() == names
    assert [item["name"] for item in model.tools[0]] == names
    assert model.tools == [model.tools[0]] * 4
    assert result.stop_reason == "submit_report"
    assert result.report == DiagnosisReport.model_validate(_report("E001"))
    assert result.final_answer is result.clarification is None
    assert result.model_call_count == result.stats.model_request_count == 3
    assert result.tool_call_count == result.stats.tool_execution_count == 3
    assert model.histories[2] == result.messages[:-2]
    done = result.messages[-1].tool_result
    assert done and done.tool_call_id == "submit" and done.status == "success"
    assert done.evidence_id is None and done.result == "诊断报告已成功提交"
    assert result.messages[-2].tool_calls[0].arguments == _report("E001")
    (entry,) = result.evidence_index
    assert entry["evidence_id"] == "E001" and entry["round_number"] == 1
    snapshot = result.get_evidence(entry["evidence_id"])
    assert snapshot and isinstance(snapshot.result, dict) and snapshot.result["data"] == [sample]
    assert set(result.stats.context_rounds[-1].tool_result_tokens_by_name) == {
        "query_prometheus",
        "read_evidence",
    }
    _assert_rejected_at_limit(following, executions=1)
    assert following.get_evidence("E001") is None


def test_insufficient_evidence_report_with_empty_store() -> None:
    """会话尚无证据时，允许提交无引用且写明下一步核实方法的报告。"""
    model = FakeLLM(_request("pending", "submit_report", **_report()))
    result = AgentLoop(
        model, registry=ToolRegistry(), config=AgentConfig(), context_manager=ContextManager()
    ).run("支付有问题吗？")
    assert result.stop_reason == "submit_report"
    assert result.report == DiagnosisReport.model_validate(_report())
    assert result.tool_call_count == result.stats.tool_execution_count == 1
    assert not result.evidence_index


def test_plain_answer_with_terminal_definitions_in_budget() -> None:
    """默认注册终止工具后仍能直接回答，按首轮实际发送的提示词和工具定义核对预算。"""
    model = FakeLLM(Message(role="assistant", content="请提供调查窗口。"))
    result = AgentLoop(
        model,
        registry=ToolRegistry(),
        config=AgentConfig(context_budget=ContextBudget(context_window=8192)),
        context_manager=ContextManager(),
    ).run("还需要哪些信息？")
    assert result.stop_reason == "final_answer" and result.final_answer == "请提供调查窗口。"
    assert result.tool_call_count == 0
    system, user = model.histories[0]
    assert system.role == "system" and system.content and user.role == "user"
    assert all(name in SYSTEM_PROMPT for name in BUILTIN_NAMES)
    assert system.content == build_system_prompt(10)
    assert [item["name"] for item in model.tools[0]] == BUILTIN_NAMES
    definitions = [{"type": "function", "function": item} for item in model.tools[0]]
    encoded = json.dumps(definitions, ensure_ascii=False, separators=(",", ":"))
    (row,) = result.stats.context_rounds
    assert row.tool_count == 5 and row.system_tokens > 0
    assert row.tool_definition_tokens == HeuristicTokenEstimator().estimate(encoded)
    assert row.budget and row.budget.estimated_input_tokens == (
        row.system_tokens + row.user_tokens + row.tool_definition_tokens
    )


def test_fixed_prompt_does_not_register_unselected_builtins(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """固定提示词说明内置工具，但模型仅可使用实际提供的工具。"""
    monkeypatch.chdir(tmp_path)
    (tmp_path / "tools.toml").write_text('[tools]\nbuiltin = ["ask_user"]', encoding="utf-8")
    model = FakeLLM(
        _request("scope", "ask_user", question="核对哪一侧？", options=["上游", "下游"])
    )
    with load_tool_registry() as registry:
        result = AgentLoop(
            model, registry=registry, config=AgentConfig(), context_manager=ContextManager()
        ).run("调查服务")
    assert result.stop_reason == "ask_user"
    assert [item["name"] for item in model.tools[0]] == ["ask_user"]
    prompt = model.histories[0][0].content
    assert prompt == build_system_prompt(10)
    assert "只调用本轮实际提供的工具" in prompt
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
        model, registry=ToolRegistry(), config=AgentConfig(), context_manager=ContextManager()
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
    for result, call_id, output, receipt in (
        (question, "clarify", question.clarification.model_dump(), "等待用户回复"),
        (answer, "answer", {"message": answer.final_answer}, "已成功回复用户"),
    ):
        assert result.report is None
        assert result.model_call_count == result.stats.model_request_count == 1
        assert result.tool_call_count == result.stats.tool_execution_count == 1
        item = result.messages[-1].tool_result
        assert item and item.status == "success" and item.tool_call_id == call_id
        assert item.result == receipt and item.evidence_id is None
        assert result.messages[-2].tool_calls[0].arguments == output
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
def test_terminal_failure_on_last_step(decision: Message, executions: int) -> None:
    """末轮拒绝不完整报告、正文中的未知引用或错误参数，不回退到附言。"""
    decision.content = "未确认的结论 private-marker"
    model = FakeLLM(decision)
    result = AgentLoop(
        model,
        registry=ToolRegistry(),
        config=AgentConfig(max_steps=1),
        context_manager=ContextManager(),
    ).run("诊断支付。")
    _assert_rejected_at_limit(result, executions=executions)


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
    result = AgentLoop(
        model,
        registry=ToolRegistry([logs, *(tool() for tool in TERMINAL_TOOL_TYPES)]),
        config=AgentConfig(max_steps=1),
        context_manager=ContextManager(),
    ).run("核对支付。")
    _assert_rejected_at_limit(result, executions=0)
    assert not logs.calls and result.tool_call_count == 2


def test_terminal_execution_error_stops_without_exposing_exception(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """末轮终止工具执行异常时已无剩余轮数，失败说明不能泄露原始异常。"""

    def fail(self: object, arguments: dict[str, Any]) -> None:
        """模拟已进入终止工具后发生的内部故障。"""
        raise RuntimeError("private-marker")

    monkeypatch.setattr("microsre.tools.builtin.reply_to_user.ReplyToUser.execute", fail)
    model = FakeLLM(_request("failed", "reply_to_user", message="已完成"))
    result = AgentLoop(
        model,
        registry=ToolRegistry(),
        config=AgentConfig(max_steps=1),
        context_manager=ContextManager(),
    ).run("进展如何？")
    _assert_rejected_at_limit(result, executions=1, error_code="execution_error")


def test_unregistered_terminal_tools_are_unknown() -> None:
    """显式工具清单未包含终止工具时，未注册调用按普通错误回填并继续决策。"""
    model = FakeLLM(
        _request("unknown", "reply_to_user", message="不应采用"),
        Message(role="assistant", content="直接回答"),
    )
    result = AgentLoop(
        model,
        registry=ToolRegistry([GetCurrentTime()]),
        config=AgentConfig(),
        context_manager=ContextManager(),
    ).run("普通问题")
    assert [[tool["name"] for tool in batch] for batch in model.tools] == [["get_current_time"]] * 2
    assert model.histories[0] == [
        Message(role="system", content=build_system_prompt(10)),
        Message(role="user", content="普通问题"),
    ]
    feedback = model.histories[1][-1].tool_result
    assert feedback and feedback.error_code == "unknown_tool"
    assert result.stop_reason == "final_answer" and result.final_answer == "直接回答"
    assert result.model_call_count == 2 and result.stats.tool_execution_count == 0


def test_session_continues_clarification_evidence_report_and_follow_up(tmp_path: Path) -> None:
    """重建 Agent 后原样传递数字，复用旧证据并在同一次循环修正报告。"""
    manager = SessionManager(tmp_path / "isolated")
    logs = FakeTool({"order": "503", "payment": "unavailable"})
    logs.provides_evidence = True
    registry = ToolRegistry([logs, *(tool() for tool in TERMINAL_TOOL_TYPES), ReadEvidence()])

    def agent(model: FakeLLM, steps: int) -> AgentLoop:
        """共用命令级工具和目录，重建执行循环及模型客户端。"""
        return AgentLoop(
            model,
            registry=registry,
            session_manager=manager,
            config=AgentConfig(max_steps=steps),
            context_manager=ContextManager(),
        )

    first = agent(
        FakeLLM(
            _request("check", "fake_logs", service="order"),
            _request(
                "scope",
                "ask_user",
                question="查哪个时间范围？",
                options=["最近五分钟", "最近十五分钟", "最近一小时"],
            ),
        ),
        2,
    ).run("排查订单")
    assert first.stop_reason == "ask_user"
    assert first.messages[-1].tool_result.result == "等待用户回复"
    old = first.get_evidence("E001")
    assert old and old.result == "503" and old.round_number == 1
    saved = manager.get_or_create()
    assert saved.messages == first.messages[1:]

    def recall(history: Sequence[Message]) -> Message:
        """复核跨次恢复的澄清请求和工具回执，没有附加选项解析文本。"""
        assert history[1:-1] == saved.messages
        assert history[-1] == Message(role="user", content="3")
        assert history[-3].tool_calls[0].arguments["options"][2] == "最近一小时"
        return _request("read", "read_evidence", evidence_id=history[-4].tool_result.evidence_id)

    def query(history: Sequence[Message]) -> Message:
        """从旧快照拿到错误样本后进行新查询，跨轮复用工具标识。"""
        page = history[-1].tool_result.result
        assert page["data"] == ["503"] and page["evidence_id"] == "E001"
        return _request("check", "fake_logs", service="payment")

    def correct(history: Sequence[Message]) -> Message:
        """只从实际成功的回执取编号，不从文件外注入正确答案。"""
        failure = history[-1].tool_result
        assert failure.tool_call_id == "bad" and failure.status == "error"
        assert "不存在" in failure.error
        ids = [
            m.tool_result.evidence_id
            for m in history
            if m.tool_result and m.tool_result.evidence_id
        ]
        assert ids == ["E001", "E002"]
        return _request(
            "fixed",
            "submit_report",
            **(
                _report()
                | {
                    "assessment": "anomaly_detected",
                    "summary": "两侧均有错误",
                    "findings": [{"description": "订单与支付出现错误", "evidence_ids": ids}],
                }
            ),
        )

    model = FakeLLM(recall, query, _request("bad", "submit_report", **_report("E009")), correct)
    second = agent(model, 4).run("3")
    assert second.stop_reason == "submit_report" and second.report.references() == {"E001", "E002"}
    assert second.messages[-2].tool_calls[0].arguments == second.report.model_dump()
    assert second.messages[-1].tool_result.result == "诊断报告已成功提交"
    assert (
        second.model_call_count == second.tool_call_count == second.stats.tool_execution_count == 4
    )
    assert second.stats.retry_count == 0 and second.stats.context_rounds[0].message_count == 7
    assert second.get_evidence("E001") == old and second.get_evidence("E002").round_number == 2
    assert first.get_evidence("E002") is None and first.messages[1:] == saved.messages
    assert len(logs.calls) == 2 and not registry.evidence_store
    assert manager.get_or_create().messages == second.messages[1:]

    follow = FakeLLM(_request("reply", "reply_to_user", message="根据两侧的错误记录。"))
    third = agent(follow, 1).run("依据是什么？")
    assert follow.histories[0][1:-1] == second.messages[1:]
    assert third.model_call_count == third.tool_call_count == 1
    assert third.final_answer == "根据两侧的错误记录。" and third.stop_reason == "reply_to_user"
    assert third.messages[-1].tool_result.result == "已成功回复用户"
    assert manager.get_or_create().messages == third.messages[1:]
    assert len(logs.calls) == 2

    new = FakeLLM(_request("again", "fake_logs", service="payment"))
    loop = agent(new, 1)
    loop.clear_session()
    after = loop.run("新调查")
    assert len(new.histories[0]) == 2 and after.stop_reason == "max_steps"
    assert after.get_evidence("E001").result == "unavailable" and not after.get_evidence("E002")
    assert manager.get_or_create().messages == after.messages[1:]


def test_invalid_terminal_and_mixed_batches_can_be_corrected() -> None:
    """失败后继续普通模型决策，拒绝混合批次时两个请求都计数但均不执行。"""
    logs = FakeTool({"payment": "异常"})
    mixed = _request("unused", "fake_logs", service="payment")
    mixed.tool_calls.extend(_request("also", "reply_to_user", message="拒绝").tool_calls)
    model = FakeLLM(
        _request("1", "ask_user", question="多久？", options=["同一", "同一"]),
        _request("2", "reply_to_user", message=" "),
        mixed,
        _request("3", "ask_user", question="核实哪个服务？", options=["订单", "支付"]),
    )
    result = AgentLoop(
        model,
        registry=ToolRegistry([logs, *(tool() for tool in TERMINAL_TOOL_TYPES)]),
        config=AgentConfig(max_steps=4),
        context_manager=ContextManager(),
    ).run("继续")
    assert result.stop_reason == "ask_user" and not logs.calls
    assert result.stats.tool_call_count == 5 and result.stats.tool_execution_count == 1
    assert len(model.histories) == result.model_call_count == 4
    assert "不重复" in model.histories[1][-1].tool_result.error
    assert "message" in model.histories[2][-1].tool_result.error
    errors = [m.tool_result for m in model.histories[3][-2:]]
    assert [e.tool_call_id for e in errors] == ["unused", "also"]
    assert all(e.error_code == "invalid_arguments" and "单独" in e.error for e in errors)


def test_report_rejection_then_collect_missing_evidence() -> None:
    """缺失引用可先查证再提交，终止错误不占用独立重试额度。"""
    logs = FakeTool({"payment": "错误"})
    logs.provides_evidence = True
    report = _request("bad", "submit_report", **_report("E001"))
    model = FakeLLM(*([report] * 4), _request("read", "fake_logs", service="payment"), report)
    registry = ToolRegistry([logs, *(tool() for tool in TERMINAL_TOOL_TYPES), ReadEvidence()])
    result = AgentLoop(
        model, registry=registry, config=AgentConfig(max_steps=6), context_manager=ContextManager()
    ).run("调查")
    assert all("不存在" in history[-1].tool_result.error for history in model.histories[1:5])
    assert result.stop_reason == "submit_report" and result.stats.tool_execution_count == 6
    assert result.report.references() == {"E001"} and len(logs.calls) == 1


def test_report_errors_are_actionable_and_end_only_at_limit() -> None:
    """参数和业务规则失败按正常轮数计费，每条错误均完整保存。"""
    model = FakeLLM(
        _request("1", "submit_report", summary=123),
        _request("2", "submit_report", **(_report() | {"pending_checks": []})),
        _request("3", "submit_report", **(_report() | {"assessment": "no_anomaly_observed"})),
    )
    result = AgentLoop(
        model,
        registry=ToolRegistry(),
        config=AgentConfig(max_steps=3),
        context_manager=ContextManager(),
    ).run("核实")
    assert result.stop_reason == "max_steps" and result.stats.tool_execution_count == 0
    assert result.model_call_count == result.tool_call_count == 3
    errors = [m.tool_result.error for m in result.messages if m.tool_result]
    assert "必填" in errors[0] and "summary" in errors[0] and "字符串" in errors[0]
    assert "pending_checks" in errors[1] and "findings" in errors[2]
    assert SessionManager().get_or_create().messages == result.messages[1:]
