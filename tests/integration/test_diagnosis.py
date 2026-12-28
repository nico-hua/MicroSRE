"""用离线数据源验证跨轮联合取证与消息回填，不评价真实模型的自主推理能力。"""

import json
from collections.abc import Callable, Sequence
from datetime import datetime
from threading import Barrier
from typing import Any
from unittest.mock import Mock, patch

import httpx
import pytest

from microsre.agent.loop import AgentLoop
from microsre.agent.messages import AgentResult, Message, ToolCall
from microsre.agent.prompts import build_system_prompt
from microsre.agent.stats import ExecutionStats, TokenUsage
from microsre.config import AgentConfig
from microsre.context.budget import ContextBudget
from microsre.context.manager import ContextManager
from microsre.llm.exceptions import LLMConnectionError
from microsre.tools.builtin.current_time import GetCurrentTime
from microsre.tools.builtin.read_evidence import ReadEvidence
from microsre.tools.docker.client import DockerClient
from microsre.tools.docker.tools import GetContainerEvents, GetContainers
from microsre.tools.loki.client import LokiClient
from microsre.tools.loki.tools import QueryLoki
from microsre.tools.prometheus.client import PrometheusClient
from microsre.tools.prometheus.tools import ListMetrics, QueryPrometheus
from microsre.tools.registry import ToolRegistry
from microsre.tools.tempo.client import TempoClient
from microsre.tools.tempo.tools import GetTrace, SearchTraces
from tests.fakes import FakeClock, FakeLLM

_START, _END = "2026-01-01T00:00:00Z", "2026-01-01T00:02:00Z"
_WINDOW = {"start": _START, "end": _END}
_EPOCH = int(datetime.fromisoformat(_START).timestamp())
_PROJECT = "joint-test"
_TRACE = "0123456789abcdef" * 2
_LOOKUP = "/orders/{order_id}"


def _call(call_id: str, name: str, **args: Any) -> ToolCall:
    """构造具有独立标识的工具请求。"""
    return ToolCall(tool_call_id=call_id, name=name, arguments=args)


def _request(*calls: ToolCall) -> Message:
    """同一轮的全部请求须作为一个批次提交。"""
    return Message(role="assistant", tool_calls=list(calls))


def _data(history: Sequence[Message], call_id: str) -> dict[str, Any]:
    """只从本轮模型收到的消息查找唯一的成功结果。"""
    (result,) = [
        m.tool_result for m in history if m.tool_result and m.tool_result.tool_call_id == call_id
    ]
    assert result.status == "success" and isinstance(result.result, dict), result.error
    return result.result


def _window(result: dict[str, Any]) -> dict[str, str]:
    """向下一跳传递真实返回的 UTC 区间。"""
    return {"start": result["start"], "end": result["end"]}


def _run(
    model: FakeLLM,
    respond: Callable[[httpx.Request], httpx.Response],
    runner: Callable[[list[str], float], str],
) -> AgentResult:
    """仅替换网络与子进程边界，检查模型每次实际收到的历史及调用配对。"""
    clock = FakeClock()
    docker = DockerClient(_PROJECT, runner=runner)
    now = datetime.fromisoformat(_END)
    question = f"请调查 {_START} 至 {_END} 的异常及影响范围。"
    # 预留输出空间，验证跨源查询、并发回填和重试的实际输入预算。
    budget = ContextBudget(context_window=131_072, reserved_output_tokens=384, safety_margin=128)
    with (
        PrometheusClient("https://prom.invalid", transport=httpx.MockTransport(respond)) as prom,
        LokiClient("https://loki.invalid", transport=httpx.MockTransport(respond)) as loki,
        TempoClient("https://tempo.invalid", transport=httpx.MockTransport(respond)) as tempo,
    ):
        registry = ToolRegistry(
            [
                GetCurrentTime(),
                ListMetrics(prom),
                QueryPrometheus(prom),
                QueryLoki(loki),
                SearchTraces(tempo),
                GetTrace(tempo),
                GetContainers(docker, clock=lambda: now),
                GetContainerEvents(docker, clock=lambda: now),
                ReadEvidence(),
            ]
        )
        definitions = registry.for_run(ExecutionStats()).get_definitions()
        agent = AgentLoop(
            model.with_retry_options(sleep=clock.sleep),
            registry=registry,
            config=AgentConfig(context_budget=budget),
            context_manager=ContextManager(),
        )
        with (
            patch("microsre.agent.loop.monotonic", clock),
            patch("microsre.tools.builtin.current_time.datetime") as system_clock,
        ):
            system_clock.now.return_value = now
            result = agent.run(question)
    assert result.stop_reason == "final_answer"
    assert result.stats.model_request_count == len(model.histories)
    assert model.histories[0] == [
        Message(role="system", content=build_system_prompt(10)),
        Message(role="user", content=question),
    ]
    assert model.tools == [definitions] * len(model.histories)
    assert model.histories[-1] == result.messages[:-1]
    # 将每条逻辑轮次记录展开到真实请求，同轮重试必须沿用同一个历史长度。
    rounds = result.stats.context_rounds
    assert len(rounds) == result.stats.model_call_count
    assert result.stats.exceeded_rounds == 0
    assert result.stats.peak_budget_round == rounds[-1]
    assert [row.message_count for row in rounds for _ in range(row.model_request_count)] == [
        len(history) for history in model.histories
    ]
    assert sum(row.retry_count for row in rounds) == result.stats.retry_count
    for row in rounds:
        sent = result.messages[: row.message_count]
        assert row.budget is not None and row.budget.status == "normal"
        assert row.budget.input_budget_tokens == budget.input_budget_tokens
        assert row.budget.usage_ratio == pytest.approx(
            row.estimated_input_tokens / budget.input_budget_tokens
        )
        assert row.tool_count == 9 and row.tool_definition_tokens > 0
        assert row.system_tokens > 0 and row.user_tokens > 0
        assert set(row.tool_result_tokens_by_name) == {
            call.name for message in sent for call in message.tool_calls
        }
        assert row.usage == TokenUsage()
    for history in model.histories:
        assert history == result.messages[: len(history)]
        ids = [call.tool_call_id for m in history for call in m.tool_calls]
        assert ids == [m.tool_result.tool_call_id for m in history if m.tool_result]
    assert "private-marker" not in str(result.messages)
    return result


def _docker(service: str, running: bool) -> Callable[[list[str], float], str]:
    """提供固定项目内单个容器的状态与停启记录，检查真实命令中的服务名和窗口。"""
    identity = ["a" * 64, f"lab-{service}-1", _PROJECT, service, "False"]

    def run(command: list[str], timeout: float) -> str:
        """按命令内容响应，避免假定两个 Docker 工具到达顺序。"""
        assert 0 < timeout <= 30
        if command[1] == "context":
            return "unix:///var/run/docker.sock"
        if command[3:5] == ["container", "inspect"]:
            assert command[-1] == identity[0]
            if running:
                state = ["running", "healthy", 0, 0, False, "2026-01-01T00:01:00Z", ""]
            else:
                state = ["exited", "", 0, 0, False, _START, "2026-01-01T00:00:10Z"]
            return json.dumps([*identity, *state])
        assert f"label=com.docker.compose.project={_PROJECT}" in command
        assert f"label=com.docker.compose.service={service}" in command
        if command[3:5] == ["container", "ls"]:
            return identity[0]
        assert command[3] == "events"
        assert command[command.index("--since") + 1] == _START
        assert command[command.index("--until") + 1] == _END
        events = [(10, "stop"), (60, "start")] if running else [(10, "stop")]
        return "\n".join(
            json.dumps([(_EPOCH + delta) * 10**9, *identity, action, "", ""])
            for delta, action in events
        )

    return run


def _response(kind: str, rows: list[dict[str, Any]]) -> httpx.Response:
    """模拟 Prometheus 和 Loki 的成功响应，不绕过真实响应解析。"""
    return httpx.Response(
        200, json={"status": "success", "data": {"resultType": kind, "result": rows}}
    )


def _series(early: int, late: int, **labels: str) -> dict[str, Any]:
    """同一序列的两次查询点可呈现故障与恢复。"""
    return {"metric": labels, "values": [[_EPOCH + 45, str(early)], [_EPOCH + 120, str(late)]]}


def _evidence(
    target: str, *, connection_refused: bool
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """按请求的实际跳数生成相关日志与 OTLP 响应，服务与依赖分别记录。"""
    hops = ["gateway", "order"]
    if target == "redis":
        hops.append("payment")
    logs, batches = [], []
    for i, service in enumerate(hops):
        destination = hops[i + 1] if i + 1 < len(hops) else target
        database = destination in {"redis", "postgresql"}
        code = "dependency_timeout" if database else "downstream_timeout"
        status = 504
        if connection_refused:
            # Order 到 Payment 连接失败，Gateway 只看到了 Order 的服务错误。
            code, status = (
                ("downstream_unavailable", 503) if service == "order" else ("downstream_error", 502)
            )
        server_id = 2 * i + 1
        line = {
            "service": service,
            "route": ("/checkout", "/orders", "/payments")[i],
            "request_id": "req-checkout",
            "trace_id": _TRACE,
            "span_id": f"{server_id:016x}",
            "error_code": code,
            "status_code": status,
            "dependency" if database else "downstream": destination,
        }
        # Order 即使完成过写库，也可能在后续 HTTP 调用时失败。
        if service == "order" and not database:
            line["dependency"] = "postgresql"
        logs.append(
            {
                "stream": {"service_name": service},
                "values": [[str((_EPOCH + 46) * 10**9 - i), json.dumps(line)]],
            }
        )
        spans = []
        for number, kind in [(server_id, "SERVER"), (server_id + 1, "CLIENT")]:
            attrs = {"error.type": code}
            if kind == "CLIENT":
                attrs["db.system.name" if database else "server.address"] = destination
            spans.append(
                {
                    "traceId": _TRACE,
                    "spanId": f"{number:016x}",
                    "parentSpanId": f"{number - 1:016x}" if number > 1 else "",
                    "name": f"POST {line['route']}" if kind == "SERVER" else destination,
                    "kind": f"SPAN_KIND_{kind}",
                    "status": {"code": "STATUS_CODE_ERROR"},
                    "startTimeUnixNano": str((_EPOCH + 44) * 10**9 + number),
                    "endTimeUnixNano": str((_EPOCH + 46) * 10**9 - number),
                    "attributes": [
                        {"key": key, "value": {"stringValue": value}}
                        for key, value in attrs.items()
                    ],
                }
            )
        resource = {"key": "service.name", "value": {"stringValue": service}}
        batches.append({"resource": {"attributes": [resource]}, "scopeSpans": [{"spans": spans}]})
    return logs, batches


def _query_traffic(history: Sequence[Message]) -> Message:
    """确认截止时刻不晚于当前时间，选择实际发现的请求计数器。"""
    assert _data(history, "time")["unix_timestamp"] >= _EPOCH + 120
    (metric,) = [m for m in _data(history, "names")["metrics"] if m.endswith("_requests_total")]
    query = f'rate({metric}{{service="gateway"}}[30s])'
    return _request(_call("traffic", "query_prometheus", query=query, **_WINDOW))


def _find_failure(history: Sequence[Message]) -> Message:
    """根据非零错误速率选择服务和路由，保留查单是否也受影响的证据。"""
    traffic = _data(history, "traffic")
    failed = next(
        row["metric"]
        for row in traffic["data"]
        if row["metric"]["status_code"].startswith("5") and float(row["values"][0][1]) > 0
    )
    query = (
        f'{{service_name="{failed["service"]}"}} | json '
        f'| route="{failed["route"]}" | status_code >= 500'
    )
    return _request(_call("entry", "query_loki", query=query, **_window(traffic)))


def _follow_request(history: Sequence[Message]) -> Message:
    """并行回查同一请求的多跳日志及其调用链。"""
    entry = _data(history, "entry")
    line = entry["data"][0]["line"]
    query = f'{{service_name=~".+"}} | json | request_id="{line["request_id"]}"'
    return _request(
        _call("trace", "get_trace", trace_id=line["trace_id"]),
        _call("hops", "query_loki", query=query, **_window(entry)),
    )


def _check_target(history: Sequence[Message]) -> Message:
    """逐跳检查 SERVER 与日志标识，再根据失败 CLIENT 指向的目标选择容器。"""
    trace, logs = _data(history, "trace"), _data(history, "hops")
    entry = _data(history, "entry")["data"][0]["line"]
    assert trace["found"] and not trace["partial"] and trace["trace_id"] == entry["trace_id"]
    servers = {s["span_id"]: s["service"] for s in trace["data"] if s["kind"] == "SERVER"}
    lines = {r["line"]["span_id"]: r["line"] for r in logs["data"]}
    assert servers == {key: line["service"] for key, line in lines.items()}
    assert all(
        line["request_id"] == entry["request_id"] and line["trace_id"] == trace["trace_id"]
        for line in lines.values()
    )
    leaf = trace["data"][-1]
    assert leaf["kind"] == "CLIENT" and leaf["status"] == "ERROR"
    caller = lines[leaf["parent_span_id"]]
    attrs = leaf["attributes"]
    assert caller["error_code"] == attrs["error.type"]
    if "db.system.name" in attrs:
        target = attrs["db.system.name"]
        assert caller["dependency"] == target and caller["error_code"].startswith("dependency_")
        query = {"postgresql": "pg_up", "redis": "redis_up"}[target]
    else:
        target = attrs["server.address"]
        assert caller["downstream"] == target and caller["error_code"].startswith("downstream_")
        query = f'up{{instance="{target}:8000"}}'
    service = {"postgresql": "postgres"}.get(target, target)
    return _request(
        _call("reachable", "query_prometheus", query=query, **_window(logs)),
        _call("snapshot", "get_containers", service=service),
        _call("events", "get_container_events", service=service, **_window(logs)),
    )


def _summarize(history: Sequence[Message]) -> Message:
    """将历史停启与同窗业务速率交叉核对，不用当前快照排除历史故障。"""
    (snapshot,) = _data(history, "snapshot")["data"]
    events = _data(history, "events")["data"]
    (signal,) = _data(history, "reachable")["data"]
    assert snapshot["restart_count"] == 0
    assert {event["container_id"] for event in events} == {snapshot["container_id"]}
    rows = _data(history, "traffic")["data"]
    failed = [
        r["metric"]["route"]
        for r in rows
        if r["metric"]["status_code"].startswith("5") and float(r["values"][0][1]) > 0
    ]
    actions = [e["event"] for e in events]
    if actions == ["start", "stop"]:
        assert snapshot["state"] == "running"
        assert [point[1] for point in signal["values"]] == ["0", "1"]
        assert {
            r["metric"]["route"]
            for r in rows
            if r["metric"]["status_code"] == "200" and float(r["values"][-1][1]) > 0
        } == {"/checkout", _LOOKUP}
        status = "已恢复"
    else:
        assert actions == ["stop"] and snapshot["state"] == "exited"
        assert [point[1] for point in signal["values"]] == ["0", "0"]
        status = "仍停止"
    return Message(
        role="assistant", content=f"{snapshot['service']} {status}，曾影响 {', '.join(failed)}"
    )


@pytest.fixture(autouse=True)
def local_context(monkeypatch: pytest.MonkeyPatch) -> None:
    """不继承开发机 Docker 端点。"""
    monkeypatch.delenv("DOCKER_HOST", raising=False)


@pytest.mark.parametrize(
    ("target", "running", "connection_refused", "expected"),
    [
        ("redis", False, False, "redis 仍停止，曾影响 /checkout"),
        ("postgresql", False, False, "postgres 仍停止，曾影响 /checkout, /orders/{order_id}"),
        # 停机可能立即拒绝连接，也可能等待到超时。后者与 Redis 故障的入口状态码相同。
        ("payment", False, True, "payment 仍停止，曾影响 /checkout"),
        ("payment", False, False, "payment 仍停止，曾影响 /checkout"),
        ("redis", True, False, "redis 已恢复，曾影响 /checkout"),
    ],
)
def test_joint_investigation(
    target: str, running: bool, connection_refused: bool, expected: str
) -> None:
    """脚本模型不接收场景名称，也不预设后续工具的服务或追踪标识。"""
    logs, batches = _evidence(target, connection_refused=connection_refused)
    together = Barrier(2, timeout=5)

    def respond(request: httpx.Request) -> httpx.Response:
        """验证各个查询的实际编码，两个跨源查询必须同时进入传输层。"""
        path, params = request.url.path, request.url.params
        if path == "/api/v1/label/__name__/values":
            assert params["match[]"] == '{__name__=~"^microsre_.*"}'
            return httpx.Response(
                200, json={"status": "success", "data": ["microsre_http_requests_total"]}
            )
        if path == f"/api/traces/{_TRACE}":
            together.wait()
            return httpx.Response(200, json={"batches": list(reversed(batches))})
        assert _window(dict(params)) == _WINDOW
        if path == "/api/v1/query_range":
            if params["query"] != 'rate(microsre_http_requests_total{service="gateway"}[30s])':
                metric = {"redis": "redis_up", "postgresql": "pg_up"}.get(target)
                if metric:
                    assert params["query"] == metric
                    return _response("matrix", [_series(0, int(running), __name__=metric)])
                assert params["query"] == 'up{instance="payment:8000"}'
                return _response("matrix", [_series(0, 0, instance="payment:8000")])
            checkout = {"service": "gateway", "route": "/checkout"}
            checkout_status = "502" if connection_refused else "504"
            lookup_status = "504" if target == "postgresql" else "200"
            return _response(
                "matrix",
                [
                    _series(0, 4 if running else 0, **checkout, status_code="200"),
                    _series(4, 0 if running else 4, **checkout, status_code=checkout_status),
                    _series(1, 1, service="gateway", route=_LOOKUP, status_code=lookup_status),
                ],
            )
        assert path == "/loki/api/v1/query_range"
        if "request_id=" in params["query"]:
            assert params["query"] == '{service_name=~".+"} | json | request_id="req-checkout"'
            together.wait()
            return _response("streams", logs)
        assert (
            params["query"]
            == '{service_name="gateway"} | json | route="/checkout" | status_code >= 500'
        )
        return _response("streams", logs[:1])

    model = FakeLLM(
        _request(
            _call("time", "get_current_time"), _call("names", "list_metrics", prefix="microsre_")
        ),
        _query_traffic,
        _find_failure,
        _follow_request,
        _check_target,
        _summarize,
    )
    service = "postgres" if target == "postgresql" else target
    result = _run(model, respond, _docker(service, running))
    assert result.final_answer == expected
    assert result.stats.model_call_count == result.stats.model_request_count == 6
    assert result.stats.tool_call_count == result.stats.tool_execution_count == 9
    assert not result.stats.usage_complete and result.stats.usage == TokenUsage()


def test_exporter_down_with_successful_payments() -> None:
    """抓取失败时用独立的容器与成功业务样本核对数据库停机假设。"""

    def respond(request: httpx.Request) -> httpx.Response:
        """只提供采集目标的失败样本，数据库可达性本身缺报。"""
        params = request.url.params
        assert _window(dict(params)) == _WINDOW
        if params["query"] == "up":
            return _response(
                "matrix",
                [_series(0, 0, job="redis-exporter"), _series(1, 1, job="postgres-exporter")],
            )
        if params["query"] == "redis_up":
            return _response("matrix", [])
        assert (
            params["query"] == '{service_name=~".+"} | json | dependency="redis" | status_code=200'
        )
        line = json.dumps({"service": "payment", "dependency": "redis", "status_code": 200})
        return _response(
            "streams",
            [
                {
                    "stream": {"service_name": "payment"},
                    "values": [[str((_EPOCH + 90) * 10**9), line]],
                }
            ],
        )

    def cross_check(history: Sequence[Message]) -> Message:
        """从失联的抓取目标提取服务名，补查业务及运行状态。"""
        scrape = _data(history, "up")
        (job,) = [r["metric"]["job"] for r in scrape["data"] if r["values"][-1][1] == "0"]
        service = job.removesuffix("-exporter")
        query = f'{{service_name=~".+"}} | json | dependency="{service}" | status_code=200'
        return _request(
            _call("db", "query_prometheus", query=f"{service}_up", **_window(scrape)),
            _call("payments", "query_loki", query=query, **_window(scrape)),
            _call("current", "get_containers", service=service),
        )

    def answer(history: Sequence[Message]) -> Message:
        """空结果不能当作数据库可达性为零。"""
        db = _data(history, "db")
        assert db["count"] == 0 and not db["truncated"]
        payment = _data(history, "payments")["data"][0]["line"]
        current = _data(history, "current")["data"][0]
        assert current["health"] == "healthy" and current["service"] == payment["dependency"]
        assert payment["status_code"] == 200
        return Message(
            role="assistant",
            content=f"采集失败，{payment['service']} 存在成功请求，数据库停机证据不足。",
        )

    model = FakeLLM(
        _request(_call("up", "query_prometheus", query="up", **_WINDOW)), cross_check, answer
    )
    result = _run(model, respond, _docker("redis", True))
    assert result.final_answer == "采集失败，payment 存在成功请求，数据库停机证据不足。"
    assert result.stats.tool_call_count == result.stats.tool_execution_count == 4


def test_incomplete_evidence_and_retry() -> None:
    """指标截断、日志超时、链路为空时继续取证，模型重试不重放上一轮工具。"""

    def respond(request: httpx.Request) -> httpx.Response:
        """按查询范围和数量返回不同可用性的证据。"""
        params = request.url.params
        if request.url.path == "/api/search":
            assert params["q"] == '{ resource.service.name = "order" && status = error }'
            assert (params["start"], params["end"]) == (str(_EPOCH), str(_EPOCH + 120))
            return httpx.Response(200, json={"traces": []})
        assert _window(dict(params)) == _WINDOW
        if request.url.path == "/loki/api/v1/query_range":
            assert params["query"] == '{service_name="order"}'
            raise httpx.ReadTimeout("private-marker")
        if params["query"] == "up":
            assert params["limit"] == "2"
            return _response(
                "matrix",
                [_series(0, 0, instance="order:8000"), _series(1, 1, instance="gateway:8000")],
            )
        assert params["query"] == 'up{instance="order:8000"}'
        return _response("matrix", [_series(0, 0, instance="order:8000")])

    def follow(history: Sequence[Message]) -> Message:
        """由截断结果中的实例构造其他两个数据源的查询。"""
        metrics = _data(history, "targets")
        assert metrics["count"] == 1 and metrics["truncated"]
        instance = metrics["data"][0]["metric"]["instance"]
        service = instance.split(":")[0]
        query = f'{{ resource.service.name = "{service}" && status = error }}'
        return _request(
            _call("logs", "query_loki", query=f'{{service_name="{service}"}}', **_window(metrics)),
            _call("traces", "search_traces", query=query, **_window(metrics)),
            _call(
                "invalid",
                "query_prometheus",
                query=f'up{{instance="{instance}"}}',
                step_seconds=1,
                **_window(metrics),
            ),
        )

    def correct(history: Sequence[Message]) -> Message:
        """检查同批错误和空集分别回填，修正原始查询参数。"""
        errors = {
            r.tool_call_id: r.error_code
            for m in history
            if (r := m.tool_result) and r.status == "error"
        }
        assert errors == {"logs": "tool_timeout", "invalid": "invalid_arguments"}
        assert _data(history, "traces")["data"] == []
        (previous,) = [c for m in history for c in m.tool_calls if c.tool_call_id == "invalid"]
        return _request(_call("retry", previous.name, **(previous.arguments | {"step_seconds": 5})))

    def answer(history: Sequence[Message]) -> Message:
        """只确认实际观测到的抓取失败。"""
        metrics = _data(history, "retry")
        assert not metrics["truncated"] and metrics["data"][0]["values"][-1][1] == "0"
        instance = metrics["data"][0]["metric"]["instance"]
        return Message(role="assistant", content=f"{instance} 抓取失败，业务影响未知。")

    model = FakeLLM(
        _request(_call("targets", "query_prometheus", query="up", limit=1, **_WINDOW)),
        follow,
        LLMConnectionError(),
        correct,
        answer,
    )
    transport = Mock(side_effect=respond)
    result = _run(model, transport, _docker("order", True))
    assert result.final_answer == "order:8000 抓取失败，业务影响未知。"
    assert model.histories[2] == model.histories[3]
    stats = result.stats
    assert (stats.model_call_count, stats.model_request_count, stats.retry_count) == (4, 5, 1)
    assert (stats.tool_call_count, stats.tool_execution_count) == (5, 4)
    assert transport.call_count == stats.tool_execution_count
    assert stats.elapsed_seconds == 1 and not stats.usage_complete
