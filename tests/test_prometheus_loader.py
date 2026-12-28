"""在独立工作目录验证 Prometheus 配置、注册顺序和命令级连接池。"""

from collections.abc import Callable, Sequence
from pathlib import Path
from threading import Barrier, Event
from typing import Any
from unittest.mock import patch

import httpx
import pytest
from mcp import types
from typer.testing import CliRunner

from microsre.agent.loop import AgentLoop
from microsre.agent.messages import Message, ToolCall
from microsre.agent.stats import ExecutionStats
from microsre.cli import app
from microsre.config import AgentConfig
from microsre.config.tools import ToolConfigurationError, load_tool_settings
from microsre.context.manager import ContextManager
from microsre.tools.loader import ToolLoadError, load_tool_registry
from tests.fakes import BUILTIN_NAMES, FakeLLM

PROMETHEUS = """
[prometheus]
enabled = true
url = "https://metrics.invalid/prom"
"""
MCP = """
[mcp_servers.cluster]
enabled = true
url = "https://cluster.invalid/mcp"
allowed_tools = ["pods"]
"""


@pytest.fixture
def config_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """禁止读取用户的配置，所有文件只写入测试临时目录。"""
    monkeypatch.chdir(tmp_path)
    return tmp_path / "tools.toml"


@pytest.mark.parametrize(
    "content",
    [
        None,
        "[prometheus]",
        '[prometheus]\nurl = "http://localhost"',
        "[prometheus]\nenabled = false",
    ],
)
def test_disabled_by_default(config_file: Path, content: str | None) -> None:
    """只有显式启用才创建客户端，单独填写地址也不会启用。"""
    if content is not None:
        config_file.write_text(content, encoding="utf-8")
    assert not load_tool_settings().prometheus.enabled
    with (
        patch("microsre.tools.loader.PrometheusClient", side_effect=AssertionError),
        load_tool_registry() as registry,
    ):
        assert registry.list_names() == BUILTIN_NAMES


def test_environment_is_ignored(config_file: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """系统变量与 .env 均不能启用数据源或补齐 tools.toml 缺少的地址。"""
    monkeypatch.setenv("PROMETHEUS_ENABLED", "true")
    monkeypatch.setenv("PROMETHEUS_URL", "https://unwanted.invalid")
    Path(".env").write_text("PROMETHEUS_URL=https://unwanted.invalid\n", encoding="utf-8")
    assert not load_tool_settings().prometheus.enabled
    config_file.write_text("[prometheus]\nenabled = true", encoding="utf-8")
    with pytest.raises(ToolConfigurationError):
        load_tool_settings()
    config_file.write_text(PROMETHEUS, encoding="utf-8")
    settings = load_tool_settings()
    assert settings.prometheus.url == "https://metrics.invalid/prom"
    assert "metrics.invalid" not in repr(settings)


@pytest.mark.parametrize(
    "content",
    [
        "prometheus = true",
        "[tools.prometheus]",
        "[prometheus]\nenabled = 1",
        '[prometheus]\nenabled = "false"',
        "[prometheus]\nurl = 9090",
        "[prometheus]\ntimeout_seconds = 3",
        "[prometheus]\nenabled = false\nurl = 'file:///invalid'",
        "[tools]\nbuiltin = ['list_metrics']",
        "[tools]\nbuiltin = ['query_prometheus']",
    ],
)
def test_invalid_group_rejected_before_loading(config_file: Path, content: str) -> None:
    """只支持独立顶层配置，内置工具清单不能直接启用数据源工具。"""
    config_file.write_text(content, encoding="utf-8")
    with (
        patch("microsre.tools.loader.PrometheusClient", side_effect=AssertionError),
        pytest.raises(ToolConfigurationError, match="tools.toml"),
        load_tool_registry(),
    ):
        pytest.fail("无效配置不应产生注册器")


@pytest.mark.parametrize(
    "url",
    [
        "",
        "localhost:9090",
        "file:///private-marker",
        "http:///missing-host",
        "http://invalid host",
        "http://bad%20host",
        "http://user%40metrics.invalid",
        "https://metrics.invalid:",
        "https://256.256.256.256",
        "http://localhost:0",
        "http://localhost:",
        "http://localhost:65536",
        "https://user:private-marker@metrics.invalid",
        "https://@metrics.invalid",
        "https://metrics.invalid/?key=private-marker",
        "http://metrics.invalid#private-marker",
        "https://metrics.invalid?",
        "https://metrics.invalid#",
    ],
)
def test_unsafe_url_is_redacted(config_file: Path, url: str) -> None:
    """CLI 拒绝无效地址，不泄露凭据或完整端点。"""
    config_file.write_text(f'[prometheus]\nenabled = true\nurl = "{url}"', encoding="utf-8")
    with patch("microsre.tools.loader.PrometheusClient", side_effect=AssertionError):
        result = CliRunner().invoke(app, ["tools", "list"])
    assert result.exit_code == 2
    assert "prometheus" in result.stderr.lower() and "url" in result.stderr.lower()
    assert "private-marker" not in result.output and "metrics.invalid" not in result.output


def _reply(request: httpx.Request) -> httpx.Response:
    """按实际请求路径和查询表达式返回发现或查询结果。"""
    assert request.method == "GET" and request.url.host == "metrics.invalid"
    if request.url.path == "/prom/api/v1/label/__name__/values":
        return httpx.Response(200, json={"status": "success", "data": ["up"]})
    assert request.url.path == "/prom/api/v1/query"
    assert request.url.params["query"] == 'up{instance="node-a"}'
    sample = {"metric": {"instance": "node-a"}, "value": [1710000000, "0"]}
    data = {"resultType": "vector", "result": [sample]}
    return httpx.Response(200, json={"status": "success", "data": data})


def _mock_clients(
    monkeypatch: pytest.MonkeyPatch, reply: Callable[[httpx.Request], httpx.Response]
) -> list[httpx.Client]:
    """只替换传输层，记录真实 HTTPX 客户端的打开与关闭状态。"""
    opened: list[httpx.Client] = []
    client = httpx.Client

    def create(**options: Any) -> httpx.Client:
        """同一命令中出现重复构造或未释放连接时可在测试结束前发现。"""
        options["transport"] = httpx.MockTransport(reply)
        opened.append(client(**options))
        return opened[-1]

    monkeypatch.setattr(httpx, "Client", create)
    return opened


@pytest.fixture
def clients(monkeypatch: pytest.MonkeyPatch) -> list[httpx.Client]:
    """为同次加载的两个工具提供统一的离线端点。"""
    return _mock_clients(monkeypatch, _reply)


def test_list_closes_without_probing(config_file: Path, clients: list[httpx.Client]) -> None:
    """列出指标工具后关闭连接池，不能发送任何 HTTP 请求或向终端输出端点。"""
    config_file.write_text(PROMETHEUS, encoding="utf-8-sig")
    with patch.object(httpx.MockTransport, "handle_request", side_effect=AssertionError) as send:
        result = CliRunner().invoke(app, ["tools", "list"])
    send.assert_not_called()
    assert result.exit_code == 0 and "metrics.invalid" not in result.output
    assert len(clients) == 1 and clients[0].is_closed


def test_clients_are_scoped_to_loading(config_file: Path, clients: list[httpx.Client]) -> None:
    """同次加载中的多次执行共享连接池，下次加载重新建立。"""
    config_file.write_text(PROMETHEUS, encoding="utf-8")
    for count in (1, 2):
        with load_tool_registry() as registry:
            for index in range(2):
                call = ToolCall(tool_call_id=str(index), name="list_metrics")
                result = registry.for_run(ExecutionStats()).execute(call)
                assert result.status == "success"
                assert isinstance(result.result, dict) and result.result["metrics"] == ["up"]
            assert len(clients) == count and not clients[-1].is_closed
            assert not clients[-1].trust_env and not clients[-1].follow_redirects
        assert clients[-1].is_closed


def test_discovery_and_query_run_concurrently_in_order(
    config_file: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """在同一连接池内让查询先返回，模型仍按原调用顺序收到两种工具结果。"""
    config_file.write_text(PROMETHEUS, encoding="utf-8")
    entered = Barrier(2, timeout=5)
    queried = Event()

    def respond(request: httpx.Request) -> httpx.Response:
        """只有两个请求都进入传输层，且查询已返回响应，发现请求才能继续。"""
        entered.wait()
        response = _reply(request)
        if request.url.path.endswith("/query"):
            queried.set()
        else:
            assert queried.wait(5)
        return response

    clients = _mock_clients(monkeypatch, respond)
    calls = [
        ToolCall(tool_call_id="names", name="list_metrics"),
        ToolCall(
            tool_call_id="values",
            name="query_prometheus",
            arguments={"query": 'up{instance="node-a"}'},
        ),
    ]
    model = FakeLLM(
        Message(role="assistant", tool_calls=calls), Message(role="assistant", content="完成")
    )
    with load_tool_registry() as registry:
        result = AgentLoop(
            model, registry=registry, config=AgentConfig(), context_manager=ContextManager()
        ).run("列出指标并检查抓取状态")
    assert len(clients) == 1 and clients[0].is_closed
    names, values = (item.tool_result for item in model.histories[1][-2:])
    assert names and names.tool_call_id == "names" and isinstance(names.result, dict)
    assert names.result["metrics"] == ["up"]
    assert values and values.tool_call_id == "values" and isinstance(values.result, dict)
    assert values.result["result_type"] == "vector"
    assert result.stats.tool_execution_count == result.stats.tool_call_count == 2


def test_model_discovers_and_queries_metric(config_file: Path, clients: list[httpx.Client]) -> None:
    """根据实际发现的名称生成 PromQL，再从查询回填中提取标签与零值样本。"""
    config_file.write_text(PROMETHEUS, encoding="utf-8")
    discover = ToolCall(tool_call_id="discover", name="list_metrics")

    def query(history: Sequence[Message]) -> Message:
        """使用首轮工具结果构造下一轮请求。"""
        found = history[-1].tool_result
        assert found and found.tool_call_id == "discover" and isinstance(found.result, dict)
        metrics = found.result["metrics"]
        assert isinstance(metrics, list) and metrics == ["up"]
        call = ToolCall(
            tool_call_id="query",
            name="query_prometheus",
            arguments={"query": f'{metrics[0]}{{instance="node-a"}}'},
        )
        return Message(role="assistant", tool_calls=[call])

    def answer(history: Sequence[Message]) -> Message:
        """保留零值的含义，不能将其当作缺少样本。"""
        values = history[-1].tool_result
        assert values and values.tool_call_id == "query" and isinstance(values.result, dict)
        result = values.result
        assert result["source"] == "prometheus" and result["result_type"] == "vector"
        assert result["count"] == 1 and result["truncated"] is False
        data = result["data"]
        assert isinstance(data, list) and isinstance(data[0], dict)
        metric, sample = data[0]["metric"], data[0]["value"]
        assert isinstance(metric, dict) and isinstance(sample, list)
        return Message(role="assistant", content=f"{metric['instance']} 的抓取状态为 {sample[1]}")

    llm = FakeLLM(Message(role="assistant", tool_calls=[discover]), query, answer)
    with load_tool_registry() as registry:
        result = AgentLoop(
            llm, registry=registry, config=AgentConfig(), context_manager=ContextManager()
        ).run("请先确认指标名，再检查 node-a 的抓取状态")
    assert result.final_answer == "node-a 的抓取状态为 0"
    assert result.model_call_count == 3 and result.stats.tool_execution_count == 2
    assert llm.histories[2] == result.messages[:-1]
    assert len(clients) == 1 and clients[0].is_closed


@pytest.mark.parametrize("error", [RuntimeError, KeyboardInterrupt])
def test_mixed_tools_release_on_abort(
    config_file: Path, clients: list[httpx.Client], error: type[BaseException]
) -> None:
    """注册顺序不依赖表的书写顺序，使用中异常和中断都释放连接。"""
    config_file.write_text(MCP + PROMETHEUS + "[tools]\nmax_concurrency = 2", encoding="utf-8")
    with patch("microsre.tools.loader.mcp_connections") as connections:
        connect = connections.return_value.__enter__.return_value
        connect.return_value.list_tools.return_value = [
            types.Tool(name="pods", inputSchema={"type": "object"})
        ]
        with pytest.raises(error), load_tool_registry() as registry:
            assert registry.list_names() == [
                *BUILTIN_NAMES,
                "list_metrics",
                "query_prometheus",
                "cluster__pods",
            ]
            assert registry.max_concurrency == 2
            assert len(clients) == 1 and not clients[0].is_closed
            raise error
        connections.return_value.__exit__.assert_called_once()
    assert clients[0].is_closed


def test_discovery_failure_closes_pool(config_file: Path, clients: list[httpx.Client]) -> None:
    """后续 MCP 服务装配失败时也要回收已经创建的 Prometheus 客户端。"""
    config_file.write_text(PROMETHEUS + MCP, encoding="utf-8")
    with patch("microsre.tools.loader.mcp_connections") as connections:
        connect = connections.return_value.__enter__.return_value
        connect.return_value.list_tools.side_effect = OSError
        with pytest.raises(ToolLoadError), load_tool_registry():
            pytest.fail("发现失败后不能交付部分工具")
        connections.return_value.__exit__.assert_called_once()
    assert len(clients) == 1 and clients[0].is_closed


@pytest.mark.parametrize("tool", ["ListMetrics", "QueryPrometheus"])
def test_registration_failure_is_safe(
    config_file: Path, clients: list[httpx.Client], tool: str
) -> None:
    """指标工具无法注册时释放连接池，不回显内部异常或继续连接 MCP 服务。"""
    config_file.write_text(PROMETHEUS + MCP, encoding="utf-8")
    with (
        patch(f"microsre.tools.loader.{tool}", side_effect=ValueError("private-marker")),
        patch("microsre.tools.loader.mcp_connections", side_effect=AssertionError),
    ):
        result = CliRunner().invoke(app, ["tools", "list"])
    assert result.exit_code == 1 and "Prometheus" in result.stderr
    assert "private-marker" not in result.output and "metrics.invalid" not in result.output
    assert len(clients) == 1 and clients[0].is_closed
