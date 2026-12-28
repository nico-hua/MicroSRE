"""单目录会话的完整性、并发冲突、脱敏和故障恢复。"""

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from microsre.agent.messages import Message, ToolCall, ToolResult
from microsre.config import AgentConfig
from microsre.context.budget import ContextBudget
from microsre.context.compactor import InvestigationSummary
from microsre.diagnosis.evidence import EvidenceStore
from microsre.llm.exceptions import ContextWindowExceededError, LLMAuthenticationError
from microsre.session.manager import SessionError, SessionManager
from microsre.session.session import Session
from microsre.tools.registry import ToolRegistry
from tests.fakes import FakeLLM, FakeTool, make_agent, saved_evidence, saved_messages


def _snapshot() -> Session:
    """构建带一条摘要和独立证据的完整会话。"""
    store = EvidenceStore()
    key = store.save(
        tool_name="inspect",
        tool_call_id="c",
        round_number=1,
        result={"data": [{"secret": "marker1"}], "partial": True},
    )
    summary = InvestigationSummary(
        findings=[], hypotheses=[], counter_evidence=[], pending_checks=["核实 token=marker2"]
    )
    return Session(
        messages=[
            Message(role="user", content="  检查\n窗口\u2028password=marker3  "),
            Message(
                role="assistant",
                tool_calls=[
                    ToolCall(name="inspect", tool_call_id="c", arguments={"api_key": "marker4"})
                ],
            ),
            Message(
                role="tool",
                tool_result=ToolResult(
                    tool_call_id="c",
                    status="success",
                    evidence_id=key,
                    result={"data": [{"authorization": "marker5"}], "compressed": True},
                ),
            ),
            Message(
                role="assistant",
                content="Bearer marker6 密码：marker7",
            ),
        ],
        evidence=store.export(),
        summary=summary,
        summary_until=3,
    )


def test_snapshot_round_trip_and_clear(tmp_path: Path) -> None:
    """空会话不写文件，实际文件逐行保存历史和脱敏快照，不能反推压缩前的数据。"""
    manager = SessionManager(tmp_path / "store")
    assert not manager.get_or_create().messages and not manager.directory.exists()
    manager.clear()
    session = _snapshot()
    manager.save(session)
    original = manager.path.read_text(encoding="utf-8")
    assert not any(word in original for word in ("marker", "usage", "system", "tool_definitions"))
    header, user, _, _, _, evidence = map(json.loads, original.strip().split("\n"))
    assert header["version"] == 1 and header["summary_until"] == 3
    assert header["message_count"] == 4 and header["evidence_count"] == 1
    assert user["message"]["content"] == "  检查\n窗口\u2028password=[已隐藏]  "
    assert evidence["evidence"]["result"]["data"] == [{"secret": "[已隐藏]"}]
    assert "marker3" in session.messages[0].content
    loaded = manager.get_or_create()
    assert loaded.summary == session.summary
    assert loaded.created_at == session.created_at and loaded.updated_at == session.updated_at
    assert loaded.evidence == session.evidence and loaded.evidence[0].result["partial"]
    assert loaded.messages[2].tool_result.result["compressed"]
    other = manager.directory / "keep.txt"
    other.write_text("keep")
    manager.clear()
    manager.clear()
    assert other.exists() and not manager.path.exists()


@pytest.mark.parametrize(
    "failure",
    [
        "version",
        "system",
        "missing",
        "malformed",
        "pair",
        "edge",
        "bounds",
        "snapshot",
        "reference",
        "source",
        "bad_time",
        "encoding",
    ],
)
def test_corruption_is_never_silently_overwritten(failure: str) -> None:
    """对手动篡改或缺少整行的文件停止加载，显式清空无需解析。"""
    manager = SessionManager()
    manager.save(_snapshot())
    lines = [json.loads(line) for line in manager.path.read_bytes().splitlines()]
    if failure == "version":
        lines[0]["version"] = 2
    elif failure == "system":
        lines[4]["message"]["role"] = "system"
    elif failure == "missing":
        lines.pop()
    elif failure == "pair":
        lines[3]["message"]["tool_result"]["tool_call_id"] = "other"
    elif failure == "edge":
        lines[0]["summary_until"] = 2
    elif failure == "bounds":
        lines[0]["summary_until"] = 5
    elif failure == "snapshot":
        lines[-1]["evidence"]["evidence_id"] = "E003"
    elif failure == "reference":
        lines[0]["summary"]["findings"] = [{"text": "未知", "evidence_ids": ["E009"]}]
    elif failure == "source":
        lines[-1]["evidence"]["tool_name"] = "other"
    elif failure == "bad_time":
        lines[-1]["evidence"]["collected_at"] = "2026-01-01T00:00:00"
    data = b"\n".join(json.dumps(item).encode() for item in lines)
    data += {"malformed": b"private-marker", "encoding": b"\xff"}.get(failure, b"")
    manager.path.write_bytes(data)
    model = FakeLLM()
    with pytest.raises(SessionError) as error:
        make_agent(
            model,
            registry=ToolRegistry(),
            config=AgentConfig(),
        ).run("新问题")
    assert "private-marker" not in str(error.value)
    assert manager.path.read_bytes() == data and not model.histories
    manager.clear()
    assert not manager.path.exists()


def test_stale_writers_and_concurrent_clear_are_rejected() -> None:
    """在两次读取之间交错提交，后写者不得覆盖较新的历史或恢复已清空内容。"""
    manager = SessionManager()
    stale = manager.get_or_create()
    manager.save(_snapshot())
    saved = manager.path.read_bytes()
    with pytest.raises(SessionError, match="其他命令"):
        SessionManager().save(stale)
    loaded = manager.get_or_create()
    lock = manager.directory / "session.lock"
    lock.touch()
    with pytest.raises(SessionError, match="正在"):
        manager.clear()
    with pytest.raises(SessionError, match="正在"):
        manager.save(loaded)
    assert lock.exists() and manager.path.read_bytes() == saved
    lock.unlink()
    manager.clear()
    with pytest.raises(SessionError, match="其他命令"):
        manager.save(loaded)
    assert not manager.path.exists()


def test_atomic_replace_failure_never_replays_tools(monkeypatch: pytest.MonkeyPatch) -> None:
    """写入失败时旧文件仍可读取，清理临时文件且不重做本次调用。"""
    manager = SessionManager()
    manager.save(_snapshot())
    saved = manager.path.read_bytes()
    tool = FakeTool({"order": "ok"})
    model = FakeLLM(
        Message(
            role="assistant",
            tool_calls=[ToolCall(tool_call_id="a", name=tool.name, arguments={"service": "order"})],
        )
    )

    def fail(source: Path, target: Path) -> None:
        """临时文件已写入同目录，模拟系统拒绝替换。"""
        assert source.parent == target.parent.resolve() and source.is_file()
        raise OSError("private-marker")

    monkeypatch.setattr(os, "replace", fail)
    with pytest.raises(SessionError, match="保存失败") as error:
        make_agent(
            model,
            registry=ToolRegistry([tool]),
            config=AgentConfig(max_steps=1),
        ).run("查询")
    assert "private-marker" not in str(error.value)
    assert len(tool.calls) == len(model.histories) == 1
    assert list(manager.directory.iterdir()) == [manager.path]
    assert manager.path.read_bytes() == saved


@pytest.mark.parametrize("exception", [KeyboardInterrupt(), LLMAuthenticationError("拒绝")])
def test_unfinished_run_never_commits(exception: BaseException) -> None:
    """即使已完成工具调用，后续中断或模型异常仍回退到上次提交。"""
    manager = SessionManager()
    manager.save(_snapshot())
    saved = manager.path.read_bytes()
    model = FakeLLM(
        Message(role="assistant", tool_calls=[ToolCall(tool_call_id="a", name="get_current_time")]),
        exception,
    )
    with pytest.raises(type(exception)):
        make_agent(
            model,
            registry=ToolRegistry(),
            config=AgentConfig(),
        ).run("时间")
    assert len(model.histories) == 2 and manager.path.read_bytes() == saved
    with pytest.raises(ContextWindowExceededError):
        make_agent(
            FakeLLM(),
            registry=ToolRegistry(),
            config=AgentConfig(context_budget=ContextBudget(context_window=1)),
        ).run("没有空间")
    assert manager.path.read_bytes() == saved


def test_default_session_across_processes_and_isolated_directory(tmp_path: Path) -> None:
    """新解释器从同一工作目录恢复，其他目录的执行与清空不触碰默认文件。"""
    original = make_agent(
        FakeLLM(Message(role="assistant", content="收到")),
        registry=ToolRegistry(),
        config=AgentConfig(max_steps=2),
    )
    original.run("  原始输入  ")
    isolated = SessionManager(tmp_path / "other")
    ephemeral = make_agent(
        FakeLLM(Message(role="assistant", content="临时")),
        registry=ToolRegistry(),
        session_manager=isolated,
        config=AgentConfig(),
    )
    ephemeral.run("另一问题")
    assert len(isolated.get_or_create().messages) == 2
    assert isolated.path.is_file()
    ephemeral.clear_session()
    assert not isolated.path.exists()
    manager = SessionManager()
    assert all(m.role != "system" for m in manager.get_or_create().messages)
    program = """
from microsre.agent.loop import AgentLoop
from microsre.context.manager import ContextManager
from microsre.config import AgentConfig
from microsre.agent.messages import Message
from microsre.agent.prompts import build_system_prompt
from microsre.llm.base import LLMClient
from microsre.tools.registry import ToolRegistry
class Client(LLMClient):
    def chat(self, messages, tools):
        prompt=build_system_prompt(7,ToolRegistry().list_names())
        assert messages[0] == Message(role="system", content=prompt)
        assert [m.content for m in messages[1:]] == ["  原始输入  ", "收到", "3"]
        return Message(role="assistant", content="已恢复")
from microsre.session.manager import SessionManager
from microsre.agent.runner import AgentRunner
from microsre.context.tokens import HeuristicTokenEstimator
from microsre.context.compactor import HistoryCompactor
llm = Client()
config = AgentConfig(max_steps=7)
estimator = HeuristicTokenEstimator()
compactor = HistoryCompactor(llm=llm,config=config,token_estimator=estimator)
context = ContextManager(config=config,compactor=compactor,token_estimator=estimator)
runner = AgentRunner(llm=llm,registry=ToolRegistry(),context_manager=context)
AgentLoop(runner=runner,session_manager=SessionManager(),config=config).run("3")
"""
    subprocess.run([sys.executable, "-c", program], cwd=tmp_path, check=True, timeout=30)
    assert [m.content for m in manager.get_or_create().messages] == [
        "  原始输入  ",
        "收到",
        "3",
        "已恢复",
    ]
    with pytest.raises(ValueError, match="空白"):
        original.run("  ")
    original.clear_session()
    assert not manager.path.exists()


def test_incremental_summary_across_inputs_preserves_clarification() -> None:
    """压缩早期积累的大回复，保护刚回答的选项，再把整组澄清纳入后续增量摘要。"""

    class Cost:
        """用固定成本区分大回复与摘要请求中的普通文本。"""

        def estimate(self, text: str) -> int:
            """大回复单独超出窗口，摘要模型一次可处理一整组。"""
            return 60 if text.startswith('{"role":"assistant","content":"大回复') else 1

    def summary(text: str) -> Message:
        """生成没有凭空引用的有效摘要。"""
        return Message(
            role="assistant",
            content=json.dumps(
                {
                    "findings": [],
                    "hypotheses": [],
                    "counter_evidence": [],
                    "pending_checks": [text],
                },
                ensure_ascii=False,
            ),
        )

    def ask(model: FakeLLM, question: str) -> None:
        """每次输入重新装配，依赖磁盘上的摘要和绝对位置。"""
        make_agent(
            model,
            registry=ToolRegistry(),
            token_estimator=Cost(),
            config=AgentConfig(context_budget=ContextBudget(context_window=20)),
        ).run(question)

    manager = SessionManager()
    question = Message(
        role="assistant",
        tool_calls=[
            ToolCall(
                name="ask_user",
                tool_call_id="scope",
                arguments={"question": "时间范围？", "options": ["五分钟", "十五分钟", "一小时"]},
            )
        ],
    )
    # 先准备尚未压缩的完整交互。
    model = FakeLLM(Message(role="assistant", content="大回复一"), question)
    make_agent(
        model,
        registry=ToolRegistry(),
        config=AgentConfig(),
    ).run("问题一")
    make_agent(
        model,
        registry=ToolRegistry(),
        config=AgentConfig(),
    ).run("确认范围")
    model = FakeLLM(summary("范围待核实"), Message(role="assistant", content="收到"))
    ask(model, "3")
    assert len(model.histories) == 2 and not model.tools[0]
    system, saved, previous, clarification, receipt, user = model.histories[1]
    assert previous.content == "确认范围"
    assert system.role == "system" and "范围待核实" in saved.content
    assert clarification == question and receipt.tool_result.result == "等待用户回复"
    assert user.content == "3" and user.role == "user"
    session = manager.get_or_create()
    assert session.summary_until == 2 and session.messages[1].content == "大回复一"
    assert len(session.messages) == 7
    follow = FakeLLM(Message(role="assistant", content="大回复二"))
    ask(follow, "继续")
    assert len(follow.histories) == 1 and follow.histories[0][1] == saved
    assert follow.histories[0][3:6] == [question, receipt, user]

    new = FakeLLM(summary("已确认一小时"), Message(role="assistant", content="完成"))
    ask(new, "核对")
    batch = json.loads(new.histories[0][1].content)
    assert batch["previous_summary"] == session.summary.model_dump()
    assert [item["role"] for item in batch["history"]] == [
        "user",
        "assistant",
        "tool",
        "user",
        "assistant",
        "user",
        "assistant",
    ]
    assert batch["history"][3]["content"] == "3" and "大回复一" not in new.histories[0][1].content
    assert [m.role for m in new.histories[1]] == ["system", "assistant", "user"]
    assert "已确认一小时" in new.histories[1][1].content
    updated = manager.get_or_create()
    assert updated.summary_until == 9 and len(updated.messages) == 11
    assert updated.messages[:7] == session.messages
    manager.clear()
    assert manager.get_or_create().summary is None
    fresh = FakeLLM(Message(role="assistant", content="新回复"))
    ask(fresh, "新问题")
    assert len(fresh.histories[0]) == 2


def test_repeated_clarifications_preserve_unparsed_answers() -> None:
    """不限制编号范围，不改写自由输入，也不重复执行已完成的澄清。"""

    def clarify(question: str, options: list[str]) -> Message:
        """两次澄清复用同一调用标识。"""
        call = ToolCall(
            tool_call_id="q", name="ask_user", arguments={"question": question, "options": options}
        )
        return Message(role="assistant", tool_calls=[call])

    model = FakeLLM(
        clarify("检查哪项？", ["结账", "查单"]),
        clarify("时间呢？", ["今天", "昨天"]),
        Message(role="assistant", content="已记录"),
    )
    loop = make_agent(
        model,
        registry=ToolRegistry(),
        config=AgentConfig(max_steps=1),
    )
    assert loop.run("排查").clarification
    assert loop.run("99").clarification
    loop.run("  上周三  ")
    assert [m.content for m in model.histories[-1] if m.role == "user"] == [
        "排查",
        "99",
        "  上周三  ",
    ]
    assert [m.tool_result.result for m in saved_messages() if m.tool_result] == ["等待用户回复"] * 2


def test_incomplete_result_never_replaces_session() -> None:
    """保存阶段也必须拒绝半批结果，保留原来可恢复的记录。"""
    manager = SessionManager()
    manager.save(_snapshot())
    old = manager.path.read_bytes()
    session = manager.get_or_create()
    session.messages.extend(
        [
            Message(role="user", content="查时间"),
            Message(
                role="assistant", tool_calls=[ToolCall(tool_call_id="x", name="get_current_time")]
            ),
        ]
    )
    with pytest.raises(SessionError, match="保存失败"):
        manager.save(session)
    assert manager.path.read_bytes() == old


def test_reader_always_restores_previous_snapshot() -> None:
    """不需要额外配置即可读取同一会话中已保存的证据。"""
    manager = SessionManager()
    manager.save(_snapshot())
    read = Message(
        role="assistant",
        tool_calls=[
            ToolCall(tool_call_id="read", name="read_evidence", arguments={"evidence_id": "E001"})
        ],
    )
    make_agent(
        FakeLLM(read),
        registry=ToolRegistry(),
        config=AgentConfig(max_steps=1),
    ).run("读取")
    assert saved_messages()[-1].tool_result.status == "success"
    assert saved_evidence().get("E001") == manager.get_or_create().evidence[0]
    assert manager.get_or_create().evidence[0].result["partial"]
