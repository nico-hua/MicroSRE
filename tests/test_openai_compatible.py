"""通过模拟 HTTP 传输验证真实 SDK 的请求和响应，全程离线。"""

import json
import os
import subprocess
import sys
import traceback
from copy import deepcopy
from pathlib import Path

import httpx
import pytest

from microsre.agent.loop import AgentLoop
from microsre.agent.messages import Message, ToolCall, ToolResult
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
from microsre.tools.base import ToolDefinition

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

    def __init__(self, response: httpx.Response | httpx.TransportError) -> None:
        """保存离线响应及实际收到的请求。"""
        self.response = response
        self.requests: list[httpx.Request] = []
        self.transport = httpx.MockTransport(self.handle)

    def handle(self, request: httpx.Request) -> httpx.Response:
        """捕获 SDK 序列化后的完整请求，不触发网络连接。"""
        self.requests.append(request)
        if isinstance(self.response, httpx.TransportError):
            raise self.response
        return self.response


def completion(message: object, finish_reason: str = "stop") -> httpx.Response:
    """构造 Chat Completions 的单候选响应。"""
    return httpx.Response(
        200,
        json={
            "id": "chatcmpl-local",
            "object": "chat.completion",
            "model": "test-model",
            "created": 1,
            "choices": [{"index": 0, "message": message, "finish_reason": finish_reason}],
        },
    )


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


def test_agent_loop_reuses_client_without_leaking_history() -> None:
    """同一适配器可服务多次调查，Agent 只看到项目消息。"""
    api = MockAPI(completion({"role": "assistant", "content": "按业务边界拆分服务。"}))
    with OpenAICompatibleClient(transport=api.transport) as client:
        agent = AgentLoop(llm=client, system_prompt="回答架构问题")
        result = agent.run("请简单介绍微服务架构。")
        agent.run("什么是服务边界？")

    assert result.final_answer == "按业务边界拆分服务。"
    assert result.stop_reason == "final_answer"
    assert (result.model_call_count, result.tool_call_count) == (1, 0)
    assert result.messages == [
        Message(role="system", content="回答架构问题"),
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
            {"role": "system", "content": "回答架构问题"},
            {"role": "user", "content": question},
        ]


def test_missing_credentials_fail_only_at_construction(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """使用兼容客户端时才校验配置，不能回退到 SDK 自带的环境变量。"""
    (tmp_path / ".env").write_text("LLM_MODEL=test\nLLM_BASE_URL=https://example.invalid/v1\n")
    monkeypatch.setenv("LLM_API_KEY", "ignored-marker")
    monkeypatch.setenv("OPENAI_API_KEY", "ignored-marker")
    with pytest.raises(LLMConfigurationError, match="LLM_API_KEY"):
        OpenAICompatibleClient()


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
    ("response", "expected"),
    [
        (httpx.ConnectError(MARKER), LLMConnectionError),
        (httpx.ReadTimeout(MARKER), LLMTimeoutError),
        (httpx.Response(408, text=MARKER), LLMTimeoutError),
        (httpx.Response(504, text=MARKER), LLMTimeoutError),
        (httpx.Response(401, json={"error": {"message": MARKER}}), LLMAuthenticationError),
        (httpx.Response(403, text=MARKER), LLMAuthenticationError),
        (httpx.Response(429, text=MARKER), LLMRateLimitError),
        (httpx.Response(503, text=MARKER), LLMServiceError),
        (httpx.Response(400, text=MARKER), LLMServiceError),
    ],
)
def test_request_errors_are_sanitized_and_not_retried(
    response: httpx.Response | httpx.TransportError,
    expected: type[LLMError],
    caplog: pytest.LogCaptureFixture,
) -> None:
    """断言模型异常分类、单次请求和错误信息脱敏。"""
    api = MockAPI(response)
    with OpenAICompatibleClient(transport=api.transport) as client:
        with pytest.raises(expected) as caught:
            client.chat([QUESTION], [])

    assert len(api.requests) == 1
    rendered = "".join(traceback.format_exception(caught.value)) + caplog.text
    assert MARKER not in rendered
    assert "authorization" not in rendered.lower()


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


def test_rejects_tool_inputs_before_sending() -> None:
    """工具定义、含请求的助手消息和工具结果都不能被静默丢弃。"""
    api = MockAPI(httpx.Response(500))
    tool = ToolDefinition(name="query", description="查询", parameters={})
    call = ToolCall(tool_call_id="c1", name="query")
    request = Message(role="assistant", content="先查询", tool_calls=[call])
    result = ToolResult(tool_call_id="c1", status="success", result="OK")
    with OpenAICompatibleClient(transport=api.transport) as client:
        with pytest.raises(LLMUnsupportedToolError):
            client.chat([QUESTION], [tool])
        with pytest.raises(LLMUnsupportedToolError):
            client.chat([QUESTION, request], [])
        with pytest.raises(LLMUnsupportedToolError):
            client.chat([Message(role="tool", tool_result=result), QUESTION], [])
    assert not api.requests


def test_rejects_empty_history_before_sending() -> None:
    """缺少消息时不向服务端发送空请求。"""
    api = MockAPI(httpx.Response(500))
    with OpenAICompatibleClient(transport=api.transport) as client:
        with pytest.raises(LLMError):
            client.chat([], [])
    assert not api.requests


@pytest.mark.parametrize(
    ("extra", "reason"),
    [
        (
            {
                "tool_calls": [
                    {
                        "id": "c1",
                        "type": "function",
                        "function": {"name": "query", "arguments": "{}"},
                    }
                ]
            },
            "stop",
        ),
        ({"function_call": {"name": "query", "arguments": "{}"}}, "stop"),
        ({}, "tool_calls"),
        ({}, "function_call"),
    ],
)
def test_rejects_tool_responses_even_with_text(extra: dict[str, object], reason: str) -> None:
    """响应只要出现工具请求信号，就不能把伴随文本当作最终回答。"""
    api = MockAPI(completion({"role": "assistant", "content": "正在查询", **extra}, reason))
    with OpenAICompatibleClient(transport=api.transport) as client:
        with pytest.raises(LLMUnsupportedToolError):
            client.chat([QUESTION], [])
