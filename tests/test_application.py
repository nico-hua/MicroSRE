"""通过完整应用装配与模拟传输验证连接复用、会话和工具调用。"""

import json
from collections.abc import Sequence
from contextlib import ExitStack
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, patch

import httpx
import pytest
from fastapi.testclient import TestClient

from microsre.agent.loop import AgentLoop
from microsre.agent.messages import Message, ToolCall
from microsre.agent.runner import AgentRunner
from microsre.cli.application import Application
from microsre.config import AppConfig, load_config
from microsre.context.budget import ContextBudget
from microsre.context.compactor import HistoryCompactor
from microsre.context.manager import ContextManager
from microsre.context.tokens import HeuristicTokenEstimator
from microsre.session.manager import SessionManager
from microsre.tools.compression import ToolResultCompressor
from microsre.tools.loader import ToolLoadError
from microsre.tools.prometheus.client import PrometheusClient
from microsre.tools.registry import ToolRegistry
from tests.fakes import FakeLLM, saved_evidence, saved_messages


@pytest.fixture
def config() -> AppConfig:
    """只使用临时目录的离线配置。"""
    Path(".env").write_text(
        "LLM_API_KEY=offline\nLLM_MODEL=local\nLLM_BASE_URL=https://model.invalid/v1\n",
        encoding="utf-8",
    )
    Path("tools.toml").write_text(
        '[prometheus]\nenabled=true\nurl="http://prom.invalid"\n', encoding="utf-8"
    )
    return load_config()


def _call(name: str, **args: Any) -> Message:
    """故意跨轮复用调用标识，核对配对范围。"""
    return Message(
        role="assistant", tool_calls=[ToolCall(name=name, arguments=args, tool_call_id="one")]
    )


class SizedEstimator:
    """固定输入各部分的权重，让第二次取证稳定触发历史压缩。"""

    def estimate(self, text: str) -> int:
        """完整指标列表超过单条阈值，两份精简结果合计超过窗口。"""
        payload = json.loads(text)
        if isinstance(payload, dict) and payload.get("role") == "tool":
            data = json.loads(payload["content"]).get("result")
            if isinstance(data, dict) and "metrics" in data and data["count"] > 1:
                return 130 if data.get("compressed") else 1000
        return 5


@pytest.mark.parametrize("large", [False, True])
def test_service_conversation_and_client_lifetime(config: AppConfig, large: bool) -> None:
    """两个快照跨输入连续编号，报告可纠错，清空后只传递新问题。"""
    requests = []
    if large:
        agent = config.agent.model_copy(
            update={
                "context_budget": ContextBudget(context_window=250),
                "summary_max_tokens": 50,
                "tool_result_compression_threshold_tokens": 150,
            }
        )
        config = config.model_copy(update={"agent": agent})
    names = [f"metric_{i:02d}_latency_seconds" for i in range(50)]
    sessions = SessionManager()

    def respond(request: httpx.Request) -> httpx.Response:
        """用独立的指标清单模拟两次外部查询。"""
        requests.append(request)
        if len(requests) > 2:
            return httpx.Response(200, json={"status": "success", "data": ["fresh"]})
        return httpx.Response(
            200, json={"status": "success", "data": names if large else [f"up_{len(requests)}"]}
        )

    def clarify(history: Sequence[Message]) -> Message:
        """首次调查后向用户确认时间。"""
        assert history[-1].tool_result.evidence_id == "E001"
        if large:
            data = history[-1].tool_result.result
            assert data["compressed"] and data["count"] == len(names)
            assert 1 not in [row["offset"] for row in data["metrics"]]
        return _call(
            "ask_user", question="哪个时间范围？", options=["五分钟", "十五分钟", "一小时"]
        )

    def recall(history: Sequence[Message]) -> Message:
        """只依赖原样保存的选项和回复。"""
        assert history[-1].content == "3" and history[-1].role == "user"
        assert history[-2].tool_result.result == "等待用户回复"
        assert history[-3].tool_calls[0].arguments["options"][2] == "一小时"
        if large:
            return _call("read_evidence", evidence_id="E001", offset=1, limit=1)
        return _call("read_evidence", evidence_id="E001")

    def refresh(history: Sequence[Message]) -> Message:
        """回读时不能重新发送外部请求。"""
        assert history[-1].tool_result.result["data"] == ([names[1]] if large else ["up_1"])
        assert len(requests) == 1
        return _call("list_metrics")

    def summarize(history: Sequence[Message]) -> Message:
        """本次执行回读页也在摘要覆盖区间，引用只能来自已覆盖的 E001。"""
        payload = json.loads(history[1].content)
        assert payload["previous_summary"] is None and payload["question"] == "3"
        assert payload["history"][-1]["tool_name"] == "read_evidence"
        assert payload["history"][2]["result"]["compressed"]
        return Message(
            role="assistant",
            content=json.dumps(
                {
                    "findings": [{"text": "已有指标清单", "evidence_ids": ["E001"]}],
                    "hypotheses": [],
                    "counter_evidence": [],
                    "pending_checks": [],
                }
            ),
        )

    def report(history: Sequence[Message]) -> Message:
        """第一次误引，收到错误回执后按真实证据重新提交。"""
        if large:
            assert "历史调查数据" in history[1].content
            assert history[2].tool_calls[0].name == "ask_user"
            assert history[4].content == "3"
        feedback = history[-1].tool_result
        if feedback.status == "success":
            assert feedback.evidence_id == "E002"
            ids = ["E009"]
        else:
            assert "不存在" in feedback.error
            ids = [
                m.tool_result.evidence_id
                for m in history
                if m.tool_result and m.tool_result.evidence_id
            ]
            if large:
                cited = json.loads(history[1].content.split("\n", 1)[1])["findings"][0][
                    "evidence_ids"
                ]
                ids = cited + ids
        return _call(
            "submit_report",
            assessment="insufficient_evidence",
            summary="只有指标名称",
            affected_services=[],
            findings=[{"description": "已发现指标", "evidence_ids": ids}],
            hypotheses=[],
            propagation=[],
            pending_checks=["核对采样值"],
            recommendations=[],
        )

    model = FakeLLM(
        _call("list_metrics"),
        clarify,
        recall,
        refresh,
        *([summarize] if large else []),
        report,
        report,
        _call("reply_to_user", message="已检查两次指标清单。"),
        Message(role="assistant", content="新调查"),
        Message(
            role="assistant",
            tool_calls=[ToolCall(name="list_metrics", tool_call_id=f"fresh-{i}") for i in range(3)],
        ),
        Message(role="assistant", content="重新取证完成"),
    )
    manager = MagicMock()
    manager.return_value.__enter__.return_value = model
    source = PrometheusClient("http://prom.invalid", transport=httpx.MockTransport(respond))
    # 启动后修改临时配置，验证应用始终复用已校验的快照。
    Path("tools.toml").write_text("invalid", encoding="utf-8")
    Path(".env").write_text("LLM_MODEL=other", encoding="utf-8")
    with (
        ExitStack() as spies,
        patch("microsre.cli.application.OpenAICompatibleClient", manager),
        patch("microsre.tools.loader.PrometheusClient", return_value=source) as init,
        patch(
            "microsre.cli.application.HeuristicTokenEstimator",
            return_value=SizedEstimator() if large else HeuristicTokenEstimator(),
        ) as estimator,
        patch.object(
            ToolRegistry,
            "execute_for_step",
            autospec=True,
            side_effect=ToolRegistry.execute_for_step,
        ) as execute,
    ):
        constructors = [
            spies.enter_context(patch("microsre.cli.application." + cls.__name__, wraps=cls))
            for cls in (
                AgentLoop,
                AgentRunner,
                ContextManager,
                HistoryCompactor,
                ToolResultCompressor,
                SessionManager,
            )
        ]
        app = spies.enter_context(Application(config).open())
        client = spies.enter_context(TestClient(app))
        spies.enter_context(
            patch.object(ToolRegistry, "register", side_effect=AssertionError("请求期间重复注册"))
        )

        def send(text: str) -> dict[str, Any]:
            """每次请求均经过完整的 API 与会话提交路径。"""
            response = client.post("/v1/messages", json={"message": text})
            assert response.status_code == 200
            return response.json()

        assert send("排查") == {
            "stop_reason": "ask_user",
            "clarification": {
                "question": "哪个时间范围？",
                "options": ["五分钟", "十五分钟", "一小时"],
            },
        }
        registry = execute.call_args_list[0].args[0]
        registered = [registry.get(name) for name in registry.list_names()]
        first_state = execute.call_args_list[0].kwargs["state"]
        if large:
            assert saved_evidence().get("E001").result["metrics"] == names
            assert saved_messages()[2].tool_result.result["compressed"]
        result = send("3")
        assert set(result) == {"stop_reason", "report"} and result["stop_reason"] == "submit_report"
        assert result["report"]["findings"][0]["evidence_ids"] == ["E001", "E002"]
        second_state = execute.call_args.kwargs["state"]
        assert second_state is not first_state
        assert first_state.evidence_store.ids() == {"E001"}
        assert second_state.evidence_store.ids() == {"E001", "E002"}
        previous = sessions.get_or_create()
        assert len(previous.messages) == 14 and previous.messages[5].content == "3"
        if large:
            assert previous.summary_until == 8 and previous.summary.references() == {"E001"}
            assert previous.evidence[1].result["metrics"] == names
            assert model.tools[4] == []
        assert send("依据？") == {
            "stop_reason": "reply_to_user",
            "final_answer": "已检查两次指标清单。",
        }
        assert model.histories[-1][-2].tool_result.result == "诊断报告已成功提交"
        assert len(requests) == 2 and saved_evidence().ids() == {"E001", "E002"}
        assert saved_messages()[-1].tool_result.result == "已成功回复用户"
        assert all(call.args[0] is registry for call in execute.call_args_list)
        assert all(registry.get(item.tool.name) is item for item in registered)
        assert sessions.get_or_create().summary == previous.summary
        assert client.delete("/v1/session").status_code == 204
        assert send("重来") == {"stop_reason": "final_answer", "final_answer": "新调查"}
        assert [m.role for m in model.histories[-1]] == ["system", "user"]
        assert not saved_evidence().ids() and len(saved_messages()) == 2
        assert model.tools[0] == model.tools[-1]
        assert (
            "list_metrics" in model.histories[0][0].content
            and "query_loki" not in model.histories[0][0].content
        )
        assert sessions.get_or_create().summary is None
        assert sessions.get_or_create().summary_until == 0
        assert send("重新取证") == {"stop_reason": "final_answer", "final_answer": "重新取证完成"}
        fresh_state = execute.call_args.kwargs["state"]
        assert fresh_state is not second_state and fresh_state.consecutive_count == 3
        fresh = sessions.get_or_create()
        assert [e.evidence_id for e in fresh.evidence] == ["E001", "E002", "E003"]
        assert all(e.result["metrics"] == ["fresh"] for e in fresh.evidence)
        assert len(requests) == 5 and execute.call_args.args[0] is registry
        assert not source._http.is_closed
        estimator.assert_called_once()
        for factory in constructors:
            factory.assert_called_once()
    manager.assert_called_once_with(settings=config.llm)
    manager.return_value.__exit__.assert_called_once()
    init.assert_called_once()
    assert source._http.is_closed


@pytest.mark.parametrize("error", [ValueError, KeyboardInterrupt])
def test_partial_startup_releases_resources(config: AppConfig, error: type[BaseException]) -> None:
    """初始化中途出错或中断时，关闭此前已建立的所有连接。"""
    source = PrometheusClient("http://prom.invalid")
    with (
        patch("microsre.cli.application.OpenAICompatibleClient") as model,
        patch("microsre.tools.loader.PrometheusClient", return_value=source),
        patch("microsre.tools.loader.ListMetrics", side_effect=error),
        pytest.raises(KeyboardInterrupt if error is KeyboardInterrupt else ToolLoadError),
        Application(config).open(),
    ):
        pytest.fail("失败时不能启动服务")
    assert source._http.is_closed
    model.return_value.__exit__.assert_called_once()
