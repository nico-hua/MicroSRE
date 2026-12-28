"""通过模拟 HTTP 传输验证真实 SDK 的请求和响应，全程离线。"""

import json
import os
import subprocess
import sys
import traceback
from collections.abc import Callable
from contextlib import nullcontext
from copy import deepcopy
from importlib import import_module
from pathlib import Path

import httpx
import pytest
from typer.testing import CliRunner

from microsre.agent.loop import AgentLoop
from microsre.agent.messages import AgentResult, Message, ToolCall, ToolResult
from microsre.agent.prompts import build_system_prompt
from microsre.config import AgentConfig, LLMSettings, load_llm_settings, load_run_settings
from microsre.context.budget import ContextBudget
from microsre.context.manager import ContextManager
from microsre.context.tokens import HeuristicTokenEstimator
from microsre.diagnosis.evidence import EvidenceStore
from microsre.diagnosis.report import DiagnosisReport
from microsre.llm.exceptions import (
    LLMAuthenticationError,
    LLMConfigurationError,
    LLMConnectionError,
    LLMError,
    LLMInvalidResponseError,
    LLMRateLimitError,
    LLMServiceError,
    LLMTimeoutError,
    LLMUnsupportedToolError,
)
from microsre.llm.openai_compatible import OpenAICompatibleClient
from microsre.session import SessionManager
from microsre.tools.base import ToolDefinition, describe_tool
from microsre.tools.builtin import TERMINAL_TOOL_TYPES
from microsre.tools.builtin.current_time import GetCurrentTime
from microsre.tools.builtin.read_evidence import ReadEvidence
from microsre.tools.prometheus.client import PrometheusClient
from microsre.tools.prometheus.tools import ListMetrics
from microsre.tools.registry import ToolRegistry
from tests.fakes import FakeClock, FakeTool

MARKER = "offline-only-marker"
QUESTION = Message(role="user", content="介绍微服务")


@pytest.fixture(autouse=True)
def offline(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """隔离本机配置，并防止传输注入失效时意外联网。"""
    monkeypatch.chdir(tmp_path)
    for name in tuple(os.environ):
        if name.upper().startswith(("LLM_", "OPENAI_")):
            monkeypatch.delenv(name)
    (tmp_path / ".env").write_text(
        f"LLM_API_KEY={MARKER}\nLLM_BASE_URL=https://example.invalid/v1\nLLM_MODEL=test-model\n",
        encoding="utf-8",
    )

    def block_network(*args: object) -> None:
        """离线用例只允许走 MockTransport。"""
        pytest.fail("离线测试尝试访问网络")

    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", block_network)


class MockAPI:
    """在 HTTP 边界记录请求，返回预设响应或触发传输错误。"""

    def __init__(
        self,
        response: httpx.Response | httpx.TransportError | Callable[[httpx.Request], httpx.Response],
    ) -> None:
        """保存离线响应及实际收到的请求。"""
        self.response = response
        self.requests: list[httpx.Request] = []
        self.transport = httpx.MockTransport(self.handle)

    def handle(self, request: httpx.Request) -> httpx.Response:
        """捕获 SDK 序列化后的完整请求，不触发网络连接。"""
        self.requests.append(request)
        if isinstance(self.response, httpx.TransportError):
            raise self.response
        if callable(self.response):
            return self.response(request)
        return self.response


def completion(
    message: object, finish_reason: str = "stop", *, usage: dict[str, object] | None = None
) -> httpx.Response:
    """构造 Chat Completions 的单候选响应。"""
    body: dict[str, object] = {
        "id": "chatcmpl-local",
        "object": "chat.completion",
        "model": "test-model",
        "created": 1,
        "choices": [{"index": 0, "message": message, "finish_reason": finish_reason}],
    }
    if usage is not None:
        body["usage"] = usage
    return httpx.Response(200, json=body)


def test_dotenv_options_and_history_conversion(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """验证实际的 URL、认证、超时和消息顺序，调用后原始历史不变。"""
    (tmp_path / ".env").write_text(
        "LLM_API_KEY=override-value\nLLM_BASE_URL=https://gateway.invalid/api/v1/\n"
        "LLM_MODEL=override-model\nLLM_TIMEOUT_SECONDS=4.5\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("LLM_API_KEY", "ignored")
    monkeypatch.setenv("LLM_BASE_URL", "https://ignored.invalid")
    monkeypatch.setenv("LLM_MODEL", "ignored")
    monkeypatch.setenv("LLM_TIMEOUT_SECONDS", "999")
    api = MockAPI(completion({"role": "assistant", "content": "保留原文。"}))
    history = [
        Message(role="system", content="简短回答"),
        QUESTION,
        Message(role="assistant", content="各服务可以独立部署。"),
        Message(role="user", content="再举一个例子"),
    ]
    original = deepcopy(history)
    with OpenAICompatibleClient(transport=api.transport) as client:
        answer = client.chat(history, [])

    assert history == original
    assert answer == Message(role="assistant", content="保留原文。")
    (request,) = api.requests
    assert request.method == "POST"
    assert str(request.url) == "https://gateway.invalid/api/v1/chat/completions"
    assert request.headers["authorization"] == "Bearer override-value"
    assert set(request.extensions["timeout"].values()) == {4.5}
    assert json.loads(request.content) == {
        "model": "override-model",
        "stream": False,
        "messages": [
            {"role": "system", "content": "简短回答"},
            {"role": "user", "content": "介绍微服务"},
            {"role": "assistant", "content": "各服务可以独立部署。"},
            {"role": "user", "content": "再举一个例子"},
        ],
    }


def test_explicit_settings_avoid_reloading_dotenv(tmp_path: Path) -> None:
    """调用方已读取配置时，客户端复用该配置，后续文件变动不影响请求。"""
    dotenv = tmp_path / ".env"
    with dotenv.open("a", encoding="utf-8") as file:
        file.write("LLM_TIMEOUT_SECONDS=4.5\n")
    settings = load_llm_settings()
    dotenv.write_text("LLM_TIMEOUT_SECONDS=0\n", encoding="utf-8")
    api = MockAPI(completion({"role": "assistant", "content": "OK"}))
    with OpenAICompatibleClient(settings=settings, transport=api.transport) as client:
        client.chat([QUESTION])

    (request,) = api.requests
    assert set(request.extensions["timeout"].values()) == {4.5}
    assert json.loads(request.content)["model"] == "test-model"


@pytest.mark.parametrize(
    ("usage", "expected"),
    [
        (None, None),
        ({}, None),
        ({"prompt_tokens": 0, "completion_tokens": 7, "total_tokens": 7}, (0, 7, 7)),
        ({"prompt_tokens": 5, "completion_tokens": 2}, (5, 2, None)),
        ({"total_tokens": 0}, (None, None, 0)),
        ({"prompt_tokens": True, "completion_tokens": "7", "total_tokens": 8}, (None, None, 8)),
        ({"prompt_tokens": -1, "completion_tokens": 3.5, "total_tokens": None}, None),
        ({"prompt_tokens": 2.0, "completion_tokens": False, "total_tokens": "2"}, None),
    ],
)
def test_usage_only_keeps_reported_non_negative_integers(
    usage: dict[str, object] | None, expected: tuple[int | None, ...] | None
) -> None:
    """区分真实零值与缺失值，兼容服务漏报或错报时仍可正常回答。"""
    api = MockAPI(completion({"role": "assistant", "content": "OK"}, usage=usage))
    with OpenAICompatibleClient(transport=api.transport) as client:
        answer = client.chat([QUESTION])
    assert answer.content == "OK"
    counts = answer.usage
    if expected is None:
        assert counts is None
    else:
        assert counts is not None
        assert (counts.prompt_tokens, counts.completion_tokens, counts.total_tokens) == expected


def test_agent_loop_reuses_client_without_leaking_history() -> None:
    """同一适配器可服务多次调查，Agent 只看到项目消息。"""
    api = MockAPI(completion({"role": "assistant", "content": "按业务边界拆分服务。"}))
    with OpenAICompatibleClient(transport=api.transport) as client:
        agent = AgentLoop(
            llm=client,
            registry=ToolRegistry([ReadEvidence()]),
            config=AgentConfig(),
            context_manager=ContextManager(),
        )
        result = agent.run("请简单介绍微服务架构。")
        agent.clear_session()
        agent.run("什么是服务边界？")

    assert result.final_answer == "按业务边界拆分服务。"
    assert result.stop_reason == "final_answer"
    assert (result.model_call_count, result.tool_call_count) == (1, 0)
    assert result.messages == [
        Message(role="system", content=build_system_prompt(10)),
        Message(role="user", content="请简单介绍微服务架构。"),
        Message(role="assistant", content="按业务边界拆分服务。"),
    ]
    assert len(api.requests) == 2
    for request, question in zip(api.requests, ["请简单介绍微服务架构。", "什么是服务边界？"]):
        assert str(request.url) == "https://example.invalid/v1/chat/completions"
        assert request.headers["authorization"] == f"Bearer {MARKER}"
        payload = json.loads(request.content)
        assert payload["model"] == "test-model"
        assert payload["messages"] == [
            {"role": "system", "content": build_system_prompt(10)},
            {"role": "user", "content": question},
        ]


def test_missing_credentials_fail_only_at_construction(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """使用兼容客户端时才校验配置，不能回退到 SDK 自带的环境变量。"""
    (tmp_path / ".env").write_text("LLM_MODEL=test\nLLM_BASE_URL=https://example.invalid/v1\n")
    monkeypatch.setenv("LLM_API_KEY", "ignored-marker")
    monkeypatch.setenv("OPENAI_API_KEY", "ignored-marker")
    with pytest.raises(LLMConfigurationError, match="LLM_API_KEY") as caught:
        OpenAICompatibleClient()
    assert caught.value.retryable is False


def test_import_and_cli_do_not_load_credentials(tmp_path: Path) -> None:
    """在无配置的目录中导入适配器和启动 CLI 均应成功。"""
    empty = tmp_path / "empty"
    empty.mkdir()
    for args in (["-c", "import microsre.llm.openai_compatible"], ["-m", "microsre", "--help"]):
        result = subprocess.run([sys.executable, *args], cwd=empty, capture_output=True, text=True)
        assert result.returncode == 0, result.stderr


def test_sdk_does_not_forward_ambient_openai_settings(monkeypatch: pytest.MonkeyPatch) -> None:
    """向兼容服务发请求时，不能附带其他项目在系统中设置的凭据或组织信息。"""
    monkeypatch.setenv("OPENAI_API_KEY", "ignored-key")
    monkeypatch.setenv("OPENAI_BASE_URL", "https://ignored.invalid/v1")
    monkeypatch.setenv("OPENAI_ORG_ID", "ignored-org")
    monkeypatch.setenv("OPENAI_PROJECT_ID", "ignored-project")
    api = MockAPI(completion({"role": "assistant", "content": "OK"}))
    with OpenAICompatibleClient(transport=api.transport) as client:
        client.chat([QUESTION], [])

    (request,) = api.requests
    assert request.url.host == "example.invalid"
    assert request.headers["authorization"] == f"Bearer {MARKER}"
    assert "openai-organization" not in request.headers
    assert "openai-project" not in request.headers


@pytest.mark.parametrize(
    ("response", "expected", "retryable"),
    [
        (httpx.ConnectError(MARKER), LLMConnectionError, True),
        (httpx.ReadTimeout(MARKER), LLMTimeoutError, True),
        (httpx.Response(408, text=MARKER), LLMTimeoutError, True),
        (httpx.Response(504, text=MARKER), LLMTimeoutError, True),
        (httpx.Response(401, json={"error": {"message": MARKER}}), LLMAuthenticationError, False),
        (httpx.Response(403, text=MARKER), LLMAuthenticationError, False),
        (httpx.Response(429, text=MARKER), LLMRateLimitError, True),
        (httpx.Response(429, text=f"insufficient_quota {MARKER}"), LLMRateLimitError, False),
        (httpx.Response(500, text=MARKER), LLMServiceError, True),
        (httpx.Response(502, text=MARKER), LLMServiceError, True),
        (httpx.Response(503, text=MARKER), LLMServiceError, True),
        (httpx.Response(501, text=MARKER), LLMServiceError, False),
        (httpx.Response(400, text=MARKER), LLMServiceError, False),
        (httpx.Response(404, text=MARKER), LLMServiceError, False),
        (httpx.Response(422, text=MARKER), LLMServiceError, False),
    ],
)
def test_request_errors_are_sanitized_and_not_retried(
    response: httpx.Response | httpx.TransportError,
    expected: type[LLMError],
    retryable: bool,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """断言模型异常分类、单次请求和错误信息脱敏。"""
    api = MockAPI(response)
    with OpenAICompatibleClient(transport=api.transport) as client:
        with pytest.raises(expected) as caught:
            client.chat([QUESTION], [])

    assert len(api.requests) == 1
    assert caught.value.retryable is retryable
    rendered = "".join(traceback.format_exception(caught.value)) + caplog.text
    assert MARKER not in rendered
    assert "authorization" not in rendered.lower()


@pytest.mark.parametrize(
    ("error", "retryable"),
    [
        ({"code": "insufficient_quota", "message": MARKER}, False),
        ({"type": "insufficient_quota", "message": MARKER}, False),
        ({"code": "billing_hard_limit_reached", "message": MARKER}, False),
        ({"message": f"You exceeded your current quota. {MARKER}"}, False),
        ({"message": f"余额不足 {MARKER}"}, False),
        ({"message": f"额度不足 {MARKER}"}, False),
        ({"code": "rate_limit_exceeded", "message": f"Try again later. {MARKER}"}, True),
    ],
)
def test_quota_exhaustion_is_not_a_temporary_rate_limit(
    error: dict[str, str], retryable: bool
) -> None:
    """相同的 429 状态可能表示余额已用完，判断时不传播服务端原文。"""
    api = MockAPI(httpx.Response(429, json={"error": error}))
    with OpenAICompatibleClient(transport=api.transport) as client:
        with pytest.raises(LLMRateLimitError) as caught:
            client.chat([QUESTION])
    assert len(api.requests) == 1
    assert caught.value.retryable is retryable
    assert MARKER not in "".join(traceback.format_exception(caught.value))


@pytest.mark.parametrize(
    "response",
    [
        httpx.Response(200, content=b""),
        httpx.Response(200, content=MARKER, headers={"Content-Type": "application/json"}),
        httpx.Response(200, json={}),
        httpx.Response(200, json={"choices": []}),
        httpx.Response(200, json={"choices": [None]}),
        completion(None),
        completion({"role": "user", "content": MARKER}),
        completion({"role": "assistant", "content": None}),
        completion({"role": "assistant", "content": "  "}),
        completion({"role": "assistant", "content": [MARKER]}),
        completion({"role": "assistant", "content": 42}),
    ],
)
def test_invalid_response_is_not_an_answer(response: httpx.Response) -> None:
    """空响应、格式错误和非助手消息不能成为最终回答。"""
    api = MockAPI(response)
    with OpenAICompatibleClient(transport=api.transport) as client:
        with pytest.raises(LLMInvalidResponseError) as caught:
            client.chat([QUESTION], [])
    assert MARKER not in "".join(traceback.format_exception(caught.value))
    assert caught.value.retryable is False


def function_call(
    call_id: str = "c1", arguments: str = "{}", name: str = "fake_logs"
) -> dict[str, object]:
    """构造模型返回的单个 function 请求，参数保留为协议中的字符串。"""
    return {
        "id": call_id,
        "type": "function",
        "function": {"name": name, "arguments": arguments},
    }


def test_tool_response_usage_stays_out_of_replayed_history() -> None:
    """统计工具请求轮的用量，但下一轮只传模型协议允许的历史字段。"""
    call = function_call()
    replies = iter(
        [
            completion(
                {"role": "assistant", "tool_calls": [call]},
                "tool_calls",
                usage={"total_tokens": 15},
            ),
            completion({"role": "assistant", "content": "OK"}),
        ]
    )
    api = MockAPI(lambda request: next(replies))
    feedback = Message(role="tool", tool_result=ToolResult(tool_call_id="c1", status="success"))
    with OpenAICompatibleClient(transport=api.transport) as client:
        first = client.chat([QUESTION])
        second = client.chat([QUESTION, first, feedback])

    assert first.usage is not None and first.usage.total_tokens == 15
    assert second.usage is None
    assistant = json.loads(api.requests[1].content)["messages"][1]
    assert assistant == {"role": "assistant", "content": None, "tool_calls": [call]}


def _estimate_sent(value: object) -> int:
    """从 SDK 实际发出的 JSON 重算，不使用本地消息模型或协议转换函数。"""
    text = json.dumps(value, ensure_ascii=False, separators=(",", ":"))
    return HeuristicTokenEstimator().estimate(text)


def test_evidence_in_http_request_and_estimate() -> None:
    """从实际 HTTP 正文核对读取定义与证据编号的估算。"""
    call = function_call(name="list_metrics", arguments='{"limit":1}')
    responses = iter(
        [
            completion({"role": "assistant", "tool_calls": [call]}, "tool_calls"),
            completion({"role": "assistant", "content": "完成"}),
        ]
    )
    api = MockAPI(lambda _: next(responses))
    prom = MockAPI(httpx.Response(200, json={"status": "success", "data": ["up", "more"]}))
    with (
        PrometheusClient("https://prom.invalid", transport=prom.transport) as source,
        OpenAICompatibleClient(transport=api.transport) as client,
    ):
        registry = ToolRegistry([ListMetrics(source), ReadEvidence()])
        result = AgentLoop(
            client, registry=registry, config=AgentConfig(), context_manager=ContextManager()
        ).run("发现指标")
    first, second = [json.loads(request.content) for request in api.requests]
    assert first["tools"] == second["tools"]
    names = [item["function"]["name"] for item in first["tools"]]
    assert names == ["list_metrics", "read_evidence"]
    assert "provides_evidence" not in str(first)
    reply = second["messages"][-1]
    payload = {
        "tool_call_id": "c1",
        "status": "success",
        "result": {"source": "prometheus", "metrics": ["up"], "count": 1, "truncated": True},
        "error_code": None,
        "error": None,
    }
    payload["evidence_id"] = "E001"
    assert result.get_evidence("E001").result == payload["result"]
    assert reply["content"] == json.dumps(payload, separators=(",", ":"))
    row = result.stats.context_rounds[-1]
    assert row.tool_result_tokens == _estimate_sent(reply)
    assert row.tool_definition_tokens == _estimate_sent(second["tools"])


def test_compression_in_http_request_and_retry(tmp_path: Path) -> None:
    """对照两次调查，压缩回填与实际发送版本一致，不改完整证据和服务端用量。"""
    metrics = [f"service_{i}_request_duration_seconds_bucket" for i in range(51)]

    def investigate(threshold: int) -> tuple[AgentResult, bytes]:
        """第二轮模拟临时故障，要求重试逐字节复用输入且只查一次指标。"""
        call = function_call(name="list_metrics")
        replies = iter(
            [
                completion({"role": "assistant", "tool_calls": [call]}, "tool_calls"),
                httpx.Response(503, text=MARKER),
                completion({"role": "assistant", "content": "完成"}, usage={"prompt_tokens": 99}),
            ]
        )
        api = MockAPI(lambda _: next(replies))
        prom = MockAPI(httpx.Response(200, json={"status": "success", "data": metrics}))
        clock = FakeClock()
        with (
            PrometheusClient("https://prom.invalid", transport=prom.transport) as source,
            OpenAICompatibleClient(transport=api.transport, sleep=clock.sleep) as client,
        ):
            registry = ToolRegistry([ListMetrics(source), ReadEvidence()])
            result = AgentLoop(
                client,
                registry=registry,
                session_manager=SessionManager(tmp_path / str(threshold)),
                config=AgentConfig(tool_result_compression_threshold_tokens=threshold),
                context_manager=ContextManager(),
            ).run("列出指标")
        first, attempt, retry = api.requests
        assert first.content != attempt.content == retry.content
        assert len(prom.requests) == result.stats.tool_execution_count == 1
        assert result.model_call_count == 2 and result.stats.model_request_count == 3
        initial, row = result.stats.context_rounds
        assert initial.compressed_result_count == 0
        assert row.retry_count == result.stats.retry_count == 1
        assert row.usage.prompt_tokens == result.stats.usage.prompt_tokens == 99
        assert not result.stats.usage_complete
        sent = json.loads(retry.content)
        expected = sum(_estimate_sent(m) for m in sent["messages"]) + _estimate_sent(sent["tools"])
        assert row.estimated_input_tokens == expected
        assert row.tool_result_tokens == _estimate_sent(sent["messages"][-1])
        return result, retry.content

    baseline, plain = investigate(16_384)
    result, actual = investigate(128)
    assert result.messages[:3] == baseline.messages[:3]
    assert result.messages[4:] == baseline.messages[4:]
    original = baseline.messages[3].tool_result
    assert original and original.result["metrics"] == metrics[:50]
    assert json.loads(plain)["messages"][-1]["content"] == original.model_dump_json()
    row = result.stats.context_rounds[-1]
    before = baseline.stats.context_rounds[-1].estimated_input_tokens
    assert row.estimated_input_tokens_before_compression == before
    assert result.get_evidence("E001").result == original.result
    reply = json.loads(actual)["messages"][-1]
    assert reply["content"] == result.messages[-2].tool_result.model_dump_json()
    payload = json.loads(reply["content"])
    assert reply["tool_call_id"] == payload["tool_call_id"] == "c1"
    assert payload["status"] == "success" and payload["evidence_id"] == "E001"
    summary = payload["result"]
    assert summary["compressed"] and summary["truncated"] and summary["source"] == "prometheus"
    assert 0 < len(summary["metrics"]) == summary["shown_count"] < summary["count"] == 50
    assert summary["omitted_count"] == 50 - summary["shown_count"]
    for item in summary["metrics"]:
        assert item["name"] == metrics[item["offset"]]
    assert row.compressed_result_count == result.stats.compressed_result_count == 1
    assert row.saved_tokens == result.stats.saved_tokens == before - row.estimated_input_tokens > 0
    assert row.savings_ratio == pytest.approx(row.saved_tokens / before)


@pytest.mark.parametrize("terminals", [False, True])
def test_summary_and_decision_retries_keep_separate_http_snapshots(terminals: bool) -> None:
    """摘要和主模型各重试一次，在 SDK 发送边界复核预算、工具定义和回填次数。"""
    clock = FakeClock()
    # 计入完整系统提示词，保持两组测试在第一次取证后触发摘要。
    system = {"role": "system", "content": build_system_prompt(2)}
    budget = ContextBudget(
        context_window=_estimate_sent(system) + (6600 if terminals else 4600),
        reserved_output_tokens=512,
        safety_margin=88,
    )
    # 主请求携带大工具定义，加入结果后超限。无工具的摘要请求能够一次容纳整批。
    tool = FakeTool({"order": "无错误记录。" * 300})
    tool.description += "x" * 9000
    call = function_call(arguments='{"service":"order"}')
    summary = {
        "findings": [{"text": "目前未查到错误记录。", "evidence_ids": []}],
        "hypotheses": [],
        "counter_evidence": [],
        "pending_checks": ["核实时间窗口。"],
    }
    usage = {"prompt_tokens": 30, "completion_tokens": 4, "total_tokens": 34}
    summary_usage = {"prompt_tokens": 17, "completion_tokens": 5, "total_tokens": 22}
    answer = "还需核实时间窗口。"
    final_call = function_call("end", json.dumps({"message": answer}), "reply_to_user")
    last_reply = (
        completion({"role": "assistant", "tool_calls": [final_call]}, "tool_calls", usage=usage)
        if terminals
        else completion({"role": "assistant", "content": answer}, usage=usage)
    )
    replies = iter(
        [
            completion({"role": "assistant", "tool_calls": [call]}, "tool_calls", usage=usage),
            httpx.Response(503, text=MARKER),
            completion({"role": "assistant", "content": json.dumps(summary)}, usage=summary_usage),
            httpx.Response(503, text=MARKER),
            last_reply,
        ]
    )
    api = MockAPI(lambda _: next(replies))
    with OpenAICompatibleClient(transport=api.transport, sleep=clock.sleep) as client:
        result = AgentLoop(
            client,
            registry=ToolRegistry(
                [tool, *(factory() for factory in TERMINAL_TOOL_TYPES), ReadEvidence()]
                if terminals
                else [tool, ReadEvidence()]
            ),
            config=AgentConfig(max_steps=2, context_budget=budget, summary_max_tokens=512),
            context_manager=ContextManager(),
        ).run("调查订单日志。")

    initial, summarize, retry_summary, final, retry_final = api.requests
    assert summarize.content == retry_summary.content != final.content == retry_final.content
    assert clock.waits == [1, 1] and tool.calls == [{"service": "order", "limit": 10}]
    first, compact, last = [json.loads(r.content) for r in (initial, summarize, final)]
    assert "tools" not in compact and "tool_choice" not in compact
    assert [m["role"] for m in compact["messages"]] == ["system", "user"]
    payload = json.loads(compact["messages"][1]["content"])
    assert payload["question"] == "调查订单日志。" and not payload["previous_summary"]
    decision, response = payload["history"]
    assert (decision["index"], response["index"]) == (2, 3)
    assert decision["role"] == "assistant" and response["role"] == "tool"
    assert decision["tool_calls"] == [
        {"tool_call_id": "c1", "name": "fake_logs", "arguments": {"service": "order"}}
    ]
    assert response["tool_call_id"] == "c1" and response["tool_name"] == "fake_logs"
    assert response["status"] == "success" and response["result"] == tool.logs["order"]
    assert sum(map(_estimate_sent, compact["messages"])) <= budget.input_budget_tokens
    assert first["tools"] == last["tools"] and first["tool_choice"] == last["tool_choice"] == "auto"
    assert (
        first["messages"]
        == last["messages"][::2]
        == [
            system,
            {"role": "user", "content": "调查订单日志。"},
        ]
    )
    (sent_summary,) = last["messages"][1:2]
    assert sent_summary["role"] == "assistant" and "tool_calls" not in sent_summary
    assert json.loads(sent_summary["content"].split("\n", 1)[1]) == summary
    stats = result.stats
    for row, sent in zip(stats.context_rounds, (first, last), strict=True):
        expected = sum(map(_estimate_sent, sent["messages"])) + _estimate_sent(sent["tools"])
        assert row.estimated_input_tokens == expected <= budget.input_budget_tokens
        assert row.message_count == len(sent["messages"])
    initial_row, final_row = stats.context_rounds
    history_budget = budget.input_budget_tokens - initial_row.estimated_input_tokens
    assert final_row.summary_tokens == _estimate_sent(sent_summary) <= min(512, history_budget // 4)
    assert result.final_answer == answer
    if terminals:
        functions = [item["function"] for item in last["tools"]]
        assert [item["name"] for item in functions] == [
            "fake_logs",
            "submit_report",
            "ask_user",
            "reply_to_user",
            "read_evidence",
        ]
        assert functions[1]["parameters"] == DiagnosisReport.model_json_schema()
        assert result.stop_reason == "reply_to_user" and len(result.messages) == 6
        assert result.messages[-1].tool_result.tool_call_id == "end"
        assert stats.tool_execution_count == stats.tool_call_count == 2
    else:
        assert result.stop_reason == "final_answer" and len(result.messages) == 5
    assert result.messages[2].tool_calls[0].arguments == {"service": "order"}
    assert result.messages[3].tool_result.result == tool.logs["order"]
    assert result.model_call_count == 2
    assert stats.model_request_count == 3 and stats.retry_count == 1
    assert stats.history_compaction_count == stats.summary_retry_count == 1
    assert stats.summary_request_count == 2 and stats.summary_usage.model_dump() == summary_usage
    assert stats.usage.total_tokens == 2 * usage["total_tokens"] + summary_usage["total_tokens"]
    assert not stats.summary_usage_complete and not stats.usage_complete


def _run_retry_investigation(
    settings: LLMSettings, config: AgentConfig
) -> tuple[AgentResult, list[bytes]]:
    """第二轮先限流再遇到服务故障，重发请求保留历史和相同的单次超时。"""
    clock = FakeClock()
    call = function_call("order-1", '{"service":"order"}')
    responses = iter(
        [
            completion(
                {"role": "assistant", "tool_calls": [call]},
                "tool_calls",
                usage={"prompt_tokens": 5, "completion_tokens": 2, "total_tokens": 7},
            ),
            httpx.Response(429, json={"error": {"code": "rate_limit_exceeded"}}),
            httpx.Response(503, text=MARKER),
            completion(
                {"role": "assistant", "content": "订单服务报错。"},
                usage={"prompt_tokens": 15, "completion_tokens": 3, "total_tokens": 18},
            ),
        ]
    )
    api = MockAPI(lambda request: next(responses))
    tool = FakeTool({"order": "503"})
    with OpenAICompatibleClient(
        settings=settings, transport=api.transport, sleep=clock.sleep
    ) as client:
        result = AgentLoop(
            client,
            registry=ToolRegistry([tool, ReadEvidence()]),
            config=config,
            context_manager=ContextManager(),
        ).run("调查")
    first, second, third, fourth = api.requests
    assert first.content != second.content == third.content == fourth.content
    assert all(set(req.extensions["timeout"].values()) == {0.5} for req in api.requests)
    assert result.stats.model_request_count == 4 and result.stats.retry_count == 2
    assert len(tool.calls) == result.stats.tool_execution_count == 1
    assert tool.calls == [{"service": "order", "limit": 10}]
    assert result.stats.usage.total_tokens == 25 and not result.stats.usage_complete
    assert result.stop_reason == "final_answer" and result.final_answer == "订单服务报错。"
    assert clock.waits == [1, 2]

    initial, followup = result.stats.context_rounds
    sent = json.loads(fourth.content)
    expected_keys = {"model", "stream", "messages", "tool_choice", "tools"}
    assert set(json.loads(first.content)) == set(sent) == expected_keys
    system, user, assistant, observation = sent["messages"]
    assert initial.system_tokens == followup.system_tokens == _estimate_sent(system)
    assert initial.user_tokens == followup.user_tokens == _estimate_sent(user)
    assert (
        initial.tool_definition_tokens
        == followup.tool_definition_tokens
        == _estimate_sent(sent["tools"])
    )
    assert followup.assistant_tokens == _estimate_sent(assistant)
    assert followup.tool_result_tokens_by_name == {tool.name: _estimate_sent(observation)}
    assert (initial.usage.prompt_tokens, followup.usage.prompt_tokens) == (5, 15)
    assert (followup.model_request_count, followup.retry_count) == (3, 2)
    return result, [request.content for request in api.requests]


@pytest.mark.parametrize("max_retries", [0, 1])
def test_client_retry_limit_comes_from_settings(tmp_path: Path, max_retries: int) -> None:
    """由真实适配层读取非默认重试次数，模拟 HTTP 请求次数不受 SDK 放大。"""
    with (tmp_path / ".env").open("a", encoding="utf-8") as file:
        file.write(f"LLM_MAX_RETRIES={max_retries}\n")
    api = MockAPI(lambda _: httpx.Response(503, text=MARKER))
    clock = FakeClock()
    with OpenAICompatibleClient(transport=api.transport, sleep=clock.sleep) as client:
        with pytest.raises(LLMServiceError) as caught:
            client.chat_with_retry([QUESTION])
    assert caught.value.attempts == len(api.requests) == 1 + max_retries
    assert clock.waits == [1] * max_retries
    assert len({request.content for request in api.requests}) == 1
    assert MARKER not in str(caught.value)


def test_agent_retry_keeps_http_history_and_configured_timeout(tmp_path: Path) -> None:
    """调整窗口后逐字节核对所有请求，临界预算和重试均不应改变模型输入或工具回填。"""
    dotenv = tmp_path / ".env"
    with dotenv.open("a", encoding="utf-8") as file:
        file.write("LLM_TIMEOUT_SECONDS=0.5\nLLM_MAX_RETRIES=2\n")
    baseline, original = _run_retry_investigation(*load_run_settings(2))
    assert all(row.budget.input_budget_tokens == 131_072 for row in baseline.stats.context_rounds)
    SessionManager().clear()

    # 让工具回填后恰好达到预算，不依赖具体版本生成的 Schema 长度。
    input_budget = baseline.stats.context_rounds[-1].estimated_input_tokens
    with dotenv.open("a", encoding="utf-8") as file:
        file.write(
            f"LLM_CONTEXT_WINDOW={input_budget + 64 + 32}\n"
            "LLM_RESERVED_OUTPUT_TOKENS=64\nLLM_CONTEXT_SAFETY_MARGIN=32\n"
        )
    result, requests = _run_retry_investigation(*load_run_settings(2))
    assert requests == original
    assert result.messages == baseline.messages
    initial, followup = result.stats.context_rounds
    assert initial.budget is not None and initial.budget.usage_ratio < 1
    assert initial.budget.remaining_tokens == input_budget - initial.estimated_input_tokens
    assert followup.budget is not None and followup.budget.status == "warning"
    assert followup.budget.input_budget_tokens == input_budget
    assert followup.budget.exceeded_tokens == followup.budget.remaining_tokens == 0
    assert result.stats.exceeded_rounds == 0
    assert result.stats.peak_budget_round == followup


def test_payment_investigation_with_function_calling() -> None:
    """从实际发出的第二轮请求读取日志，验证 SDK 与执行循环的完整交互。"""
    question = "支付服务为什么失败？"
    evidence = "Redis connection refused"
    tool = FakeTool({"payment": evidence})
    call = function_call("pay-7", '{"service":"payment"}')

    def investigate(request: httpx.Request) -> httpx.Response:
        """第一轮请求查询，只有看到匹配的支付日志后才给出诊断。"""
        last = json.loads(request.content)["messages"][-1]
        if last["role"] == "user":
            return completion(
                {"role": "assistant", "content": None, "tool_calls": [call]}, "tool_calls"
            )
        observation = json.loads(last["content"])
        matched = last["tool_call_id"] == "pay-7" and observation["result"] == evidence
        answer = "支付服务连接 Redis 被拒绝，需核查实例状态。" if matched else "证据不足。"
        return completion({"role": "assistant", "content": answer})

    api = MockAPI(investigate)
    with OpenAICompatibleClient(transport=api.transport) as client:
        result = AgentLoop(
            client,
            registry=ToolRegistry([tool, ReadEvidence()]),
            config=AgentConfig(),
            context_manager=ContextManager(),
        ).run(question)

    first, second = [json.loads(request.content) for request in api.requests]
    initial = [
        {"role": "system", "content": build_system_prompt(10)},
        {"role": "user", "content": question},
    ]
    assert first == {
        "model": "test-model",
        "stream": False,
        "messages": initial,
        "tool_choice": "auto",
        "tools": [
            {
                "type": "function",
                "function": {
                    "name": "fake_logs",
                    "description": "查询指定服务的日志",
                    "parameters": tool.parameters.model_json_schema()
                    | {"additionalProperties": False},
                },
            },
            {"type": "function", "function": describe_tool(ReadEvidence(EvidenceStore()))},
        ],
    }
    feedback = ToolResult(tool_call_id="pay-7", status="success", result=evidence)
    assert second == first | {
        "messages": [
            *initial,
            {"role": "assistant", "content": None, "tool_calls": [call]},
            {"role": "tool", "tool_call_id": "pay-7", "content": feedback.model_dump_json()},
        ]
    }
    assert result.messages[2] == Message(
        role="assistant",
        tool_calls=[
            ToolCall(tool_call_id="pay-7", name="fake_logs", arguments={"service": "payment"})
        ],
    )
    assert tool.calls == [{"service": "payment", "limit": 10}]
    assert (result.model_call_count, result.tool_call_count) == (2, 1)
    assert result.final_answer == "支付服务连接 Redis 被拒绝，需核查实例状态。"
    assert result.stop_reason == "final_answer"


def test_cli_investigates_payment_via_sdk(monkeypatch: pytest.MonkeyPatch) -> None:
    """从 CLI 发起调查，验证 FakeTool 的日志证据经 SDK 回填后才得到诊断。"""
    question = "支付服务为什么出现错误？"
    evidence = "Redis connection refused"
    tool = FakeTool({"payment": evidence})
    registry = ToolRegistry([GetCurrentTime(), tool, ReadEvidence()])
    call = function_call("log-7", '{"service":"payment"}')
    diagnosis = "支付服务连接 Redis 被拒绝，建议核查 Redis 实例状态。"

    def investigate(request: httpx.Request) -> httpx.Response:
        """只有同一请求的成功结果含有支付日志证据时才给出诊断。"""
        last = json.loads(request.content)["messages"][-1]
        if last["role"] == "user":
            return completion(
                {"role": "assistant", "content": None, "tool_calls": [call]}, "tool_calls"
            )
        feedback = json.loads(last["content"])
        matched = (
            last["role"] == "tool"
            and last["tool_call_id"] == feedback["tool_call_id"] == "log-7"
            and feedback["status"] == "success"
            and feedback["result"] == evidence
        )
        return completion({"role": "assistant", "content": diagnosis if matched else "证据不足。"})

    api = MockAPI(investigate)
    cli = import_module("microsre.cli.app")

    def offline_client(*, settings: LLMSettings) -> OpenAICompatibleClient:
        """沿用 CLI 传入的配置，仅将 HTTP 传输切到本地模拟服务。"""
        return OpenAICompatibleClient(settings=settings, transport=api.transport)

    monkeypatch.setattr(cli, "OpenAICompatibleClient", offline_client)
    monkeypatch.setattr(cli, "load_tool_registry", lambda: nullcontext(registry))
    args = ["ask", question, "--verbose", "--max-steps", "5"]
    result = CliRunner().invoke(cli.app, args)

    assert result.exit_code == 0, result.output
    first, second = [json.loads(request.content) for request in api.requests]
    system, user = first["messages"]
    assert system["role"] == "system"
    assert any("\u4e00" <= char <= "\u9fff" for char in system["content"])
    assert user == {"role": "user", "content": question}
    functions = [item["function"] for item in first["tools"]]
    assert [function["name"] for function in functions] == [
        "get_current_time",
        "fake_logs",
        "read_evidence",
    ]
    assert functions[1]["description"] == tool.description
    assert tool.calls == [{"service": "payment", "limit": 10}]
    assert second["tools"] == first["tools"]
    assert second["messages"][-2]["tool_calls"] == [call]
    assert diagnosis in result.output
    assert "fake_logs" in result.output
    assert MARKER not in result.output
    assert "authorization" not in result.output.lower()


def test_multiple_calls_keep_text_and_send_each_error_to_model() -> None:
    """同轮混合业务错误、执行失败和成功时，每个结果都须关联原请求。"""
    calls = [
        function_call("missing", name="not_registered"),
        function_call("invalid", '{"service":"payment","limit":"5"}'),
        function_call("failed", '{"service":"payment"}'),
        function_call("ok", '{"service":"order"}', name="query_order_logs"),
    ]
    assistant = {"role": "assistant", "content": "查询支付和订单日志", "tool_calls": calls}
    responses = iter(
        [
            completion(assistant, "tool_calls"),
            completion({"role": "assistant", "content": "仅查到订单日志。"}),
        ]
    )
    api = MockAPI(lambda request: next(responses))
    payment = FakeTool({"payment": RuntimeError(MARKER)})
    order = FakeTool({"order": "正常"}, name="query_order_logs")
    with OpenAICompatibleClient(transport=api.transport) as client:
        result = AgentLoop(
            client,
            registry=ToolRegistry([payment, order, ReadEvidence()]),
            config=AgentConfig(),
            context_manager=ContextManager(),
        ).run("调查支付故障")

    assert result.tool_call_count == 4
    assert payment.calls == [{"service": "payment", "limit": 10}]
    assert order.calls == [{"service": "order", "limit": 10}]
    first, second = [json.loads(request.content) for request in api.requests]
    assert [tool["function"]["name"] for tool in first["tools"]] == [
        "fake_logs",
        "query_order_logs",
        "read_evidence",
    ]
    assert second["tools"] == first["tools"]
    assert second["messages"][:2] == first["messages"]
    replay, *feedback = second["messages"][2:]
    assert replay == assistant
    ids = ["missing", "invalid", "failed", "ok"]
    assert [item["role"] for item in feedback] == ["tool"] * 4
    assert [item["tool_call_id"] for item in feedback] == ids
    results = [json.loads(item["content"]) for item in feedback]
    assert [item["tool_call_id"] for item in results] == ids
    assert [item["status"] for item in results] == ["error", "error", "error", "success"]
    assert [item["error_code"] for item in results[:3]] == [
        "unknown_tool",
        "invalid_arguments",
        "execution_error",
    ]
    assert all(item["error"] for item in results[:3])
    assert MARKER not in api.requests[1].content.decode()
    assert results[-1]["result"] == "正常"


def test_tool_choice_is_optional_and_history_is_unchanged() -> None:
    """带工具时仍能直接回答，嵌套参数和乱序返回的结果按原样发送。"""
    tool = ToolDefinition(name="query", description="查询", parameters={"type": "object"})
    first = ToolCall(tool_call_id="a", name="query", arguments={"filter": ["支付", None, True]})
    second = ToolCall(tool_call_id="b", name="query")
    history = [
        QUESTION,
        Message(role="assistant", tool_calls=[first, second]),
        Message(role="tool", tool_result=ToolResult(tool_call_id="b", status="success")),
        Message(
            role="tool",
            tool_result=ToolResult(tool_call_id="a", status="success", result={"记录": [1]}),
        ),
    ]
    original = deepcopy((history, tool))
    api = MockAPI(completion({"role": "assistant", "content": "已查询。"}))
    with OpenAICompatibleClient(transport=api.transport) as client:
        reply = client.chat(history, [tool])

    assert reply == Message(role="assistant", content="已查询。")
    assert (history, tool) == original
    payload = json.loads(api.requests[0].content)
    assert payload["tool_choice"] == "auto"
    _, request, b, a = payload["messages"]
    assert json.loads(request["tool_calls"][0]["function"]["arguments"]) == first.arguments
    assert [b["tool_call_id"], a["tool_call_id"]] == ["b", "a"]
    assert json.loads(b["content"])["result"] is None
    assert json.loads(a["content"])["result"] == {"记录": [1]}


def test_rejects_unpaired_history_before_sending() -> None:
    """缺少、重复、错误配对或被其他消息打断的工具结果都不能发给模型。"""
    api = MockAPI(httpx.Response(500))
    call = ToolCall(tool_call_id="c1", name="query")
    request = Message(role="assistant", content="先查询", tool_calls=[call])
    result = Message(role="tool", tool_result=ToolResult(tool_call_id="c1", status="success"))
    wrong = Message(role="tool", tool_result=ToolResult(tool_call_id="c2", status="success"))
    with OpenAICompatibleClient(transport=api.transport) as client:
        for history in (
            [QUESTION, request],
            [result, QUESTION],
            [request, wrong],
            [request, result, result],
            [request, QUESTION, result],
        ):
            with pytest.raises(LLMError):
                client.chat(history)
    assert not api.requests


def test_rejects_empty_history_before_sending() -> None:
    """缺少消息时不向服务端发送空请求。"""
    api = MockAPI(httpx.Response(500))
    with OpenAICompatibleClient(transport=api.transport) as client:
        with pytest.raises(LLMError):
            client.chat([], [])
    assert not api.requests


def test_rejects_non_finite_history_before_sending() -> None:
    """手动构造的调用参数也必须能编码为合法 JSON，不能泄露原值。"""
    api = MockAPI(httpx.Response(500))
    call = ToolCall(tool_call_id="a", name="query", arguments={MARKER: float("inf")})
    history = [
        Message(role="assistant", tool_calls=[call]),
        Message(role="tool", tool_result=ToolResult(tool_call_id="a", status="success")),
    ]
    with OpenAICompatibleClient(transport=api.transport) as client:
        with pytest.raises(LLMError) as caught:
            client.chat(history)
    assert not api.requests
    assert MARKER not in "".join(traceback.format_exception(caught.value))


def test_tool_calls_are_preserved_even_with_stop_and_text() -> None:
    """部分兼容服务同时返回 stop 和工具请求，不能把说明文字当作最终回答。"""
    call = function_call("c1", '{"filter":{"tags":["支付",false,null],"score":0.5}}', "query")
    api = MockAPI(completion({"role": "assistant", "content": "正在查询", "tool_calls": [call]}))
    with OpenAICompatibleClient(transport=api.transport) as client:
        message = client.chat([QUESTION])
    assert message == Message(
        role="assistant",
        content="正在查询",
        tool_calls=[
            ToolCall(
                tool_call_id="c1",
                name="query",
                arguments={"filter": {"tags": ["支付", False, None], "score": 0.5}},
            )
        ],
    )


@pytest.mark.parametrize(
    "calls",
    [
        None,
        [],
        {},
        "invalid",
        [None],
        [{}],
        [function_call() | {"type": "custom"}],
        [{"id": "c1", "function": {"name": "query", "arguments": "{}"}}],
        [function_call() | {"function": None}],
        [function_call() | {"function": {"name": "query"}}],
        [function_call() | {"function": {"name": "query", "arguments": {}}}],
        [function_call() | {"function": {"arguments": "{}"}}],
        [{"type": "function", "function": {"name": "query", "arguments": "{}"}}],
        [function_call("")],
        [function_call("  ")],
        [function_call() | {"id": 42}],
        [function_call(name="")],
        [function_call(name="  ")],
        [function_call(arguments='{"service":"payment"}'), function_call()],
        [function_call(arguments='{"service":"payment"}'), function_call("c2", arguments=MARKER)],
        [function_call(arguments="[]")],
        [function_call(arguments="null")],
        [function_call(arguments='"text"')],
        [function_call(arguments="42")],
        [function_call(arguments='{"x":NaN}')],
        [function_call(arguments='{"x":1e500}')],
    ],
)
def test_invalid_tool_calls_are_sanitized_before_execution(calls: object) -> None:
    """整轮校验通过后才能执行工具，异常不能泄露原始响应或参数。"""
    message = {"role": "assistant", "content": MARKER, "tool_calls": calls}
    api = MockAPI(completion(message, "tool_calls"))
    tool = FakeTool({"payment": "OK"})
    with OpenAICompatibleClient(transport=api.transport) as client:
        with pytest.raises(LLMInvalidResponseError) as caught:
            AgentLoop(
                client,
                registry=ToolRegistry([tool, ReadEvidence()]),
                config=AgentConfig(),
                context_manager=ContextManager(),
            ).run("查询日志")
    assert tool.calls == []
    assert len(api.requests) == 1
    assert MARKER not in "".join(traceback.format_exception(caught.value))


@pytest.mark.parametrize("reason", ["length", "content_filter"])
def test_incomplete_tool_response_cannot_trigger_execution(reason: str) -> None:
    """即使已收到一条完整请求，被截断或过滤的工具调用批次也不能执行。"""
    calls = [function_call(arguments='{"service":"payment"}')]
    api = MockAPI(completion({"role": "assistant", "tool_calls": calls}, reason))
    tool = FakeTool({"payment": "OK"})
    with OpenAICompatibleClient(transport=api.transport) as client:
        with pytest.raises(LLMInvalidResponseError):
            AgentLoop(
                client,
                registry=ToolRegistry([tool, ReadEvidence()]),
                config=AgentConfig(max_steps=1),
                context_manager=ContextManager(),
            ).run("查询支付日志")
    assert tool.calls == []


def test_tool_finish_reason_requires_calls() -> None:
    """只有结束原因指示工具调用时，也不能直接返回伴随的文本。"""
    api = MockAPI(completion({"role": "assistant", "content": "正在查询"}, "tool_calls"))
    with OpenAICompatibleClient(transport=api.transport) as client:
        with pytest.raises(LLMInvalidResponseError):
            client.chat([QUESTION])


@pytest.mark.parametrize(
    ("extra", "reason"),
    [
        ({"function_call": {"name": "query", "arguments": "{}"}}, "stop"),
        ({}, "function_call"),
    ],
)
def test_rejects_legacy_function_call_even_with_text(extra: dict[str, object], reason: str) -> None:
    """拒绝旧版 function_call 字段和结束原因，不能直接返回伴随的文本。"""
    api = MockAPI(completion({"role": "assistant", "content": "正在查询", **extra}, reason))
    with OpenAICompatibleClient(transport=api.transport) as client:
        with pytest.raises(LLMUnsupportedToolError) as caught:
            client.chat([QUESTION], [])
    assert caught.value.retryable is False
