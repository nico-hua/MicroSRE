"""通过真实注册器和离线 HTTP 传输验证 Prometheus 指标发现。"""

import json
from collections.abc import Iterator
from threading import Barrier

import httpx
import pytest
from pydantic import JsonValue

from microsre.agent.loop import AgentLoop
from microsre.agent.messages import Message, ToolCall, ToolResult
from microsre.agent.prompts import build_system_prompt
from microsre.config import AgentConfig
from microsre.context.manager import ContextManager
from microsre.tools.prometheus.client import PrometheusClient, PrometheusResponseError
from microsre.tools.prometheus.tools import ListMetrics
from microsre.tools.registry import ToolRegistry
from tests.fakes import FakeLLM

_URL = "https://metrics.invalid/private-marker"


def call(identifier: str = "discover", /, **arguments: JsonValue) -> ToolCall:
    """构造只包含模型可见参数的查询。"""
    return ToolCall(tool_call_id=identifier, name="list_metrics", arguments=arguments)


def execute(reply: httpx.Response | httpx.RequestError, **arguments: JsonValue) -> ToolResult:
    """通过统一执行入口验证响应转换、超时和错误脱敏。"""

    def respond(request: httpx.Request) -> httpx.Response:
        """返回指定响应或抛出模拟网络异常。"""
        if isinstance(reply, httpx.RequestError):
            raise reply
        return reply

    with PrometheusClient(_URL, transport=httpx.MockTransport(respond)) as client:
        return ToolRegistry([ListMetrics(client)]).execute(call(**arguments))


@pytest.mark.parametrize(
    ("size", "limit", "truncated"), [(0, 50, False), (1, 1, False), (2, 1, True), (120, 100, True)]
)
def test_discovery(size: int, limit: int, truncated: bool) -> None:
    """区分无数据、恰好满页、多出一条以及服务端忽略数量上限。"""
    names = [f"metric_{i}" for i in range(size)]
    requests: list[httpx.Request] = []

    def respond(request: httpx.Request) -> httpx.Response:
        """记录实际发送的请求，模拟服务端截断提示以外的普通告警。"""
        requests.append(request)
        return httpx.Response(200, json={"status": "success", "data": names, "warnings": ["note"]})

    with PrometheusClient(_URL, transport=httpx.MockTransport(respond)) as client:
        registry = ToolRegistry([ListMetrics(client)])
        result = registry.execute(call() if limit == 50 else call(limit=limit))
    (request,) = requests
    assert request.method == "GET" and request.url.host == "metrics.invalid"
    assert request.url.path == "/private-marker/api/v1/label/__name__/values"
    assert request.url.params.multi_items() == [("limit", str(limit + 1))]
    assert request.content == b""
    assert set(request.extensions["timeout"].values()) == {30.0}
    assert result == ToolResult(
        tool_call_id="discover",
        status="success",
        result={
            "source": "prometheus",
            "metrics": names[:limit],
            "count": min(size, limit),
            "truncated": truncated,
        },
    )


def test_literal_selector_and_timeout() -> None:
    """引号、反斜杠和正则符号均为前缀字面内容，不能拼入其他标签条件。"""
    prefix = '支付.a+|b[0]\\\\",job=~".*'
    requests: list[httpx.Request] = []

    def reply(request: httpx.Request) -> httpx.Response:
        """模拟包含特殊字符的 UTF-8 指标名。"""
        requests.append(request)
        return httpx.Response(200, json={"status": "success", "data": [prefix + "_total"]})

    class ShortQuery(ListMetrics):
        """模拟工具自行设定底层时限。"""

        timeout_seconds = 1.75

    with PrometheusClient(_URL, transport=httpx.MockTransport(reply)) as client:
        result = ToolRegistry([ShortQuery(client)]).execute(call(prefix=prefix))
    (request,) = requests
    assert set(request.extensions["timeout"].values()) == {1.75}
    selector = request.url.params["match[]"]
    assert selector.startswith("{__name__=~") and selector.endswith("}")
    pattern = json.loads(selector[len("{__name__=~") : -1])
    assert pattern == r'^支付\.a\+\|b\[0\]\\\\",job=\~"\.\*.*'
    assert isinstance(result.result, dict) and result.result["metrics"] == [prefix + "_total"]


def test_direct_call_uses_defaults_and_rejects_compressed_response() -> None:
    """直接调用也应补齐参数，并拒绝服务端未遵守编码协商的结果。"""

    def respond(request: httpx.Request) -> httpx.Response:
        """用未知的压缩格式验证客户端在读取前检查编码。"""
        assert request.headers["accept-encoding"] == "identity"
        assert request.url.params.multi_items() == [("limit", "51")]
        return httpx.Response(
            200, headers={"content-encoding": "unknown"}, stream=httpx.ByteStream(b"{}")
        )

    with PrometheusClient(_URL, transport=httpx.MockTransport(respond)) as client:
        with pytest.raises(PrometheusResponseError):
            ListMetrics(client).execute({})


@pytest.mark.parametrize(
    "arguments",
    [
        {"prefix": True},
        {"prefix": "a\nb"},
        {"prefix": "x" * 257},
        {"limit": 0},
        {"limit": 101},
        {"limit": "3"},
        {"limit": True},
        {"url": _URL},
        {"timeout_seconds": 1},
        {"match[]": "up"},
        {"headers": {}},
    ],
)
def test_invalid_parameters_never_sent(arguments: dict[str, JsonValue]) -> None:
    """注册器严格限制参数，模型无权替换数据源、查询表达式或传输配置。"""

    def unexpected(request: httpx.Request) -> httpx.Response:
        """参数校验失败时不应进入 HTTP 层。"""
        pytest.fail("非法参数触发了请求")

    with PrometheusClient(_URL, transport=httpx.MockTransport(unexpected)) as client:
        registry = ToolRegistry([ListMetrics(client)])
        (definition,) = registry.get_definitions()
        schema = definition["parameters"]
        assert not schema["additionalProperties"]
        assert set(schema["properties"]) == {"prefix", "limit"}
        assert "PromQL" in definition["description"] and "private-marker" not in str(definition)
        result = registry.execute(call(**arguments))
    assert result.error_code == "invalid_arguments" and "private-marker" not in str(result)


@pytest.mark.parametrize(
    ("failure", "kind"),
    [
        (httpx.ConnectError(_URL), "ConnectionError"),
        (httpx.ReadTimeout(_URL), "tool_timeout"),
        (httpx.RemoteProtocolError(_URL), "PrometheusResponseError"),
        (httpx.Response(302, headers={"location": _URL}), "PrometheusHTTPError"),
        (httpx.Response(403, json={"detail": _URL}), "PrometheusHTTPError"),
        (httpx.Response(503, content=_URL), "PrometheusHTTPError"),
        (httpx.Response(408), "tool_timeout"),
        (httpx.Response(504), "tool_timeout"),
        (httpx.Response(503, json={"status": "error", "errorType": "timeout"}), "tool_timeout"),
        (httpx.Response(200, json={"status": "error", "error": _URL}), "PrometheusAPIError"),
        (httpx.Response(422, json={"status": "error", "error": _URL}), "PrometheusAPIError"),
        (httpx.Response(200, content=_URL), "PrometheusResponseError"),
        (httpx.Response(200, content=b"\xff"), "PrometheusResponseError"),
    ],
)
def test_safe_errors(failure: httpx.RequestError | httpx.Response, kind: str) -> None:
    """HTTP、API、网络和解析错误均保留配对标识，禁止回填连接地址或异常正文。"""
    result = execute(failure)
    assert result.tool_call_id == "discover" and result.status == "error" and result.result is None
    if kind == "tool_timeout":
        assert result.error_code == kind
    else:
        assert result.error_code == "execution_error" and kind in str(result.error)
    assert "private-marker" not in str(result) and "metrics.invalid" not in str(result)


@pytest.mark.parametrize(
    "payload",
    [
        [],
        None,
        {},
        {"data": []},
        {"status": "success"},
        {"status": "other", "data": []},
        {"status": "success", "data": None},
        {"status": "success", "data": {}},
        {"status": "success", "data": "up"},
        {"status": "success", "data": ["a", 1]},
        {"status": "success", "data": [""]},
        {"status": "success", "data": ["\n"]},
    ],
)
def test_invalid_payload(payload: object) -> None:
    """缺少成功状态或数据结构错误不能解释为成功的空列表。"""
    result = execute(httpx.Response(200, content=json.dumps(payload)))
    assert result.error_code == "execution_error" and "PrometheusResponseError" in str(result.error)


def test_discovery_masks_credentials_in_names() -> None:
    """即使远端把敏感信息写进名称，工具也只返回脱敏值。"""
    response = httpx.Response(200, json={"status": "success", "data": ["token=private-marker"]})
    reply = execute(response)
    assert reply.status == "success" and reply.result["metrics"] == ["token=[已隐藏]"]


def test_bounded_stream_and_result() -> None:
    """没有 Content-Length 时也须及时停止读取，结果大小按转义后的 UTF-8 字节计。"""

    class Chunks(httpx.SyncByteStream):
        """模拟过长的分块响应。"""

        def __iter__(self) -> Iterator[bytes]:
            """跨过上限后若仍在读则立即失败。"""
            yield b" " * 1048576
            yield b" "
            pytest.fail("读取了超限响应的剩余内容")

    response = httpx.Response(200, stream=Chunks())
    failure = execute(response)
    assert failure.error_code == "execution_error" and response.is_closed
    name = '指标"\\' * 1000
    result = execute(httpx.Response(200, json={"status": "success", "data": [name, name + "b"]}))
    assert result.result == {
        "source": "prometheus",
        "metrics": [name],
        "count": 1,
        "truncated": True,
    }
    assert (
        len(json.dumps(result.result, ensure_ascii=False, separators=(",", ":")).encode()) <= 16384
    )


def test_concurrent_discovery_returns_paired_evidence_to_model() -> None:
    """同一客户端两次并行请求使用独立参数，部分失败后下一轮仍可继续发现。"""
    barrier = Barrier(2, timeout=5)

    def respond(request: httpx.Request) -> httpx.Response:
        """以同步点证明实际重叠，无需等待真实网络或按耗时推测。"""
        params = request.url.params
        if "match[]" in params:
            barrier.wait()
            if params["match[]"] == '{__name__=~"^order_.*"}':
                raise httpx.ReadTimeout(_URL)
            assert params["match[]"] == '{__name__=~"^payment_.*"}'
            assert params["limit"] == "2"
            return httpx.Response(
                200, json={"status": "success", "data": ["payment_total", "payment_failed"]}
            )
        return httpx.Response(200, json={"status": "success", "data": ["up"]})

    requests = Message(
        role="assistant",
        tool_calls=[call("slow", prefix="order_"), call("ok", prefix="payment_", limit=1)],
    )
    again = Message(role="assistant", tool_calls=[call("all")])
    llm = FakeLLM(requests, again, Message(role="assistant", content="部分查询超时。"))
    with PrometheusClient(_URL, transport=httpx.MockTransport(respond)) as client:
        registry = ToolRegistry([ListMetrics(client)])
        result = AgentLoop(
            llm, registry=registry, config=AgentConfig(), context_manager=ContextManager()
        ).run("发现指标")
    user = Message(role="user", content="发现指标")
    timeout = ToolResult(
        tool_call_id="slow", status="error", error_code="tool_timeout", error="工具执行超时"
    )
    found = ToolResult(
        tool_call_id="ok",
        status="success",
        evidence_id="E001",
        result={
            "source": "prometheus",
            "metrics": ["payment_total"],
            "count": 1,
            "truncated": True,
        },
    )
    assert llm.histories[1] == [
        Message(role="system", content=build_system_prompt(10)),
        user,
        requests,
        Message(role="tool", tool_result=timeout),
        Message(role="tool", tool_result=found),
    ]
    final = ToolResult(
        tool_call_id="all",
        status="success",
        evidence_id="E002",
        result={
            "source": "prometheus",
            "metrics": ["up"],
            "count": 1,
            "truncated": False,
        },
    )
    assert llm.histories[2] == [*llm.histories[1], again, Message(role="tool", tool_result=final)]
    assert result.stats.tool_call_count == result.stats.tool_execution_count == 3
    assert result.stop_reason == "final_answer" and "private-marker" not in str(llm.histories)
