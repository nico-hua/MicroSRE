"""通过完整应用装配与模拟传输验证连接复用、会话和工具调用。"""

from collections.abc import Sequence
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, patch

import httpx
import pytest
from fastapi.testclient import TestClient

from microsre.agent.messages import Message, ToolCall
from microsre.cli.application import Application
from microsre.config import AppConfig, load_config
from microsre.tools.loader import ToolLoadError
from microsre.tools.prometheus.client import PrometheusClient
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


def test_service_conversation_and_client_lifetime(config: AppConfig) -> None:
    """两个快照跨输入连续编号，报告可纠错，清空后只传递新问题。"""
    requests = []

    def respond(request: httpx.Request) -> httpx.Response:
        """用独立的指标清单模拟两次外部查询。"""
        requests.append(request)
        return httpx.Response(200, json={"status": "success", "data": [f"up_{len(requests)}"]})

    def clarify(history: Sequence[Message]) -> Message:
        """首次调查后向用户确认时间。"""
        assert history[-1].tool_result.evidence_id == "E001"
        return _call(
            "ask_user", question="哪个时间范围？", options=["五分钟", "十五分钟", "一小时"]
        )

    def recall(history: Sequence[Message]) -> Message:
        """只依赖原样保存的选项和回复。"""
        assert history[-1].content == "3" and history[-1].role == "user"
        assert history[-2].tool_result.result == "等待用户回复"
        assert history[-3].tool_calls[0].arguments["options"][2] == "一小时"
        return _call("read_evidence", evidence_id="E001")

    def refresh(history: Sequence[Message]) -> Message:
        """回读时不能重新发送外部请求。"""
        assert history[-1].tool_result.result["data"] == ["up_1"] and len(requests) == 1
        return _call("list_metrics")

    def report(history: Sequence[Message]) -> Message:
        """第一次误引，收到错误回执后按真实证据重新提交。"""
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
        report,
        report,
        _call("reply_to_user", message="已检查两次指标清单。"),
        Message(role="assistant", content="新调查"),
    )
    manager = MagicMock()
    manager.return_value.__enter__.return_value = model
    source = PrometheusClient("http://prom.invalid", transport=httpx.MockTransport(respond))
    # 启动后修改临时配置，验证应用始终复用已校验的快照。
    Path("tools.toml").write_text("invalid", encoding="utf-8")
    Path(".env").write_text("LLM_MODEL=other", encoding="utf-8")
    with (
        patch("microsre.cli.application.OpenAICompatibleClient", manager),
        patch("microsre.tools.loader.PrometheusClient", return_value=source) as init,
        Application(config).open() as app,
        TestClient(app) as client,
    ):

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
        result = send("3")
        assert set(result) == {"stop_reason", "report"} and result["stop_reason"] == "submit_report"
        assert result["report"]["findings"][0]["evidence_ids"] == ["E001", "E002"]
        assert send("依据？") == {
            "stop_reason": "reply_to_user",
            "final_answer": "已检查两次指标清单。",
        }
        assert model.histories[-1][-2].tool_result.result == "诊断报告已成功提交"
        assert len(requests) == 2 and saved_evidence().ids() == {"E001", "E002"}
        assert saved_messages()[-1].tool_result.result == "已成功回复用户"
        assert client.delete("/v1/session").status_code == 204
        assert send("重来") == {"stop_reason": "final_answer", "final_answer": "新调查"}
        assert [m.role for m in model.histories[-1]] == ["system", "user"]
        assert not saved_evidence().ids() and len(saved_messages()) == 2
        assert model.tools[0] == model.tools[-1]
        assert (
            "list_metrics" in model.histories[0][0].content
            and "query_loki" not in model.histories[0][0].content
        )
        assert not source._http.is_closed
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
