"""用同步点验证同轮并发、按序准备与回填，以及中断时的线程回收。"""

from collections.abc import Callable
from concurrent.futures import Future, ThreadPoolExecutor, wait
from threading import Barrier, Event, Lock, Thread, current_thread
from typing import Any

import pytest
from pydantic import BaseModel, field_validator

from microsre.agent.loop import AgentLoop
from microsre.agent.messages import Message, ToolCall
from microsre.agent.stats import ExecutionStats
from microsre.config import AgentConfig
from microsre.context.manager import ContextManager
from microsre.llm.exceptions import LLMTimeoutError
from microsre.tools import registry as registry_module
from microsre.tools.builtin import builtin_factories
from microsre.tools.registry import ToolRegistry
from tests.fakes import FakeClock, FakeLLM, FakeTool, LogQuery


class Probe:
    """由用例控制执行顺序的线程安全查询工具。"""

    name = "probe"
    description = "离线查询"
    parameters: type[BaseModel] = LogQuery
    supports_concurrency = True
    provides_evidence = True

    def __init__(self, action: Callable[[str], str]) -> None:
        """注入每个服务的测试动作。"""
        self.action = action

    def execute(self, arguments: dict[str, Any]) -> str:
        """在通过参数校验后执行测试动作。"""
        return self.action(arguments["service"])


def calls(*services: str) -> list[ToolCall]:
    """生成可按原位置核对的调用，重复查询也有独立标识。"""
    return [
        ToolCall(tool_call_id=f"q{i}", name="probe", arguments={"service": name})
        for i, name in enumerate(services)
    ]


@pytest.mark.parametrize("bad", [0, -1, True, False, 1.5, "3", None])
def test_invalid_registry_concurrency(bad: Any) -> None:
    """直接构造注册器也必须遵守正整数约束。"""
    with pytest.raises(ValueError, match="max_concurrency"):
        ToolRegistry(max_concurrency=bad)


def test_builtin_metadata_is_local() -> None:
    """系统时钟和证据回读可并发，终止工具须独占批次，两类执行元数据都不提供给模型。"""
    registry = ToolRegistry(factory() for factory in builtin_factories().values())
    assert registry.max_concurrency == 4
    assert registry.execute_batch([]) == []
    for name in registry.list_names():
        registered = registry.get(name)
        assert registered and registered.terminal == (
            name in {"submit_report", "ask_user", "reply_to_user"}
        )
        assert registered.supports_concurrency == (name in {"get_current_time", "read_evidence"})
        assert "concurrency" not in str(registered.definition)
        assert "terminal" not in registered.definition


@pytest.mark.parametrize("limit", [2, 4])
def test_limit_bounds_active_calls_but_not_batch_size(limit: int) -> None:
    """每组必须凑齐指定数量才能继续，记录实际同时进入工具的峰值。"""
    barrier = Barrier(limit, timeout=5)
    lock = Lock()
    active = peak = 0

    def measure(service: str) -> str:
        """在所有同组任务进入前保持活动状态。"""
        nonlocal active, peak
        with lock:
            active += 1
            peak = max(peak, active)
        try:
            barrier.wait()
            return service
        finally:
            with lock:
                active -= 1

    stats = ExecutionStats()
    registry = ToolRegistry([Probe(measure)], max_concurrency=limit).for_run(stats)
    services = [str(i) for i in range(3 * limit)]
    results = registry.execute_batch(calls(*services))
    assert [item.result for item in results] == services
    assert peak == limit and active == 0
    assert stats.tool_call_count == stats.tool_execution_count == len(services)


def test_custom_tool_is_serial_by_default() -> None:
    """未声明安全的工具与其他调用互斥。"""
    order: list[str] = []
    threads = []

    def record(name: str) -> str:
        """记录跨工具的实际执行顺序。"""
        order.append(name)
        threads.append(current_thread())
        return name

    class SerialTool(FakeTool):
        """未声明并发能力的第三方工具。"""

        def execute(self, arguments: dict[str, Any]) -> str:
            """使用相同的记录器核对回退路径。"""
            return record(arguments["service"])

    jobs = calls("first", "second", "third", "fourth")
    for item in jobs[1:3]:
        item.name = "fake_logs"
    registry = ToolRegistry([Probe(record), SerialTool({})])
    results = registry.execute_batch(jobs)
    assert order == ["first", "second", "third", "fourth"]
    assert [r.result for r in results] == order
    assert threads[1] is threads[2]


def test_one_worker_preserves_order_even_across_resource_groups() -> None:
    """上限为一时，独立工具不能越过同一资源的第二个请求。"""
    order: list[str] = []

    def record(service: str) -> str:
        """记录真正的进入顺序，不能只看已排序的结果。"""
        order.append(service)
        return service

    class SharedProbe(Probe):
        """前两项请求使用同一个资源。"""

        concurrency_group = object()

    independent = Probe(record)
    independent.name = "independent"
    jobs = calls("first", "second", "third")
    jobs[2].name = independent.name
    registry = ToolRegistry([SharedProbe(record), independent], max_concurrency=1)
    assert [r.result for r in registry.execute_batch(jobs)] == ["first", "second", "third"]
    assert order == ["first", "second", "third"]


@pytest.mark.parametrize("provides_evidence", [False, True])
def test_out_of_order_completion_and_model_retry(provides_evidence: bool) -> None:
    """首个查询必须等第三个查询进入，验证及时补位、下一轮历史和重试不重放。"""
    last_started = Event()
    first_started = Event()
    finished: list[str] = []
    lock = Lock()

    def lookup(service: str) -> str:
        """第二个查询先完成，释放一个线程执行第三个查询。"""
        if service == "first":
            first_started.set()
            assert last_started.wait(5)
        elif service == "second":
            assert first_started.wait(5)
        else:
            last_started.set()
        with lock:
            finished.append(service)
        return service

    batch = Message(role="assistant", tool_calls=calls("first", "second", "third"))
    model = FakeLLM(batch, LLMTimeoutError(), Message(role="assistant", content="完成"))
    probe = Probe(lookup)
    probe.provides_evidence = provides_evidence
    registry = ToolRegistry([probe], max_concurrency=2)
    result = AgentLoop(
        model.with_retry_options(sleep=lambda _: None),
        registry=registry,
        config=AgentConfig(),
        context_manager=ContextManager(),
    ).run("调查")
    assert finished[0] == "second" and sorted(finished) == ["first", "second", "third"]
    assert model.histories[1] == model.histories[2] == result.messages[:-1]
    replies = [m.tool_result for m in model.histories[1] if m.tool_result]
    assert [(r.tool_call_id, r.result) for r in replies] == [
        ("q0", "first"),
        ("q1", "second"),
        ("q2", "third"),
    ]
    assert result.stats.retry_count == 1 and result.stats.model_request_count == 3
    assert result.tool_call_count == result.stats.tool_execution_count == 3
    assert model.tools[0] == model.tools[1] == model.tools[2]
    if provides_evidence:
        assert [r.evidence_id for r in replies] == ["E001", "E002", "E003"]
        assert [row["tool_call_id"] for row in result.evidence_index] == ["q0", "q1", "q2"]
        for reply in replies:
            entry = result.get_evidence(reply.evidence_id)
            assert entry and entry.result == reply.result and entry.round_number == 1
    else:
        assert result.evidence_index == []
        assert all("evidence_id" not in reply.model_dump() for reply in replies)


def test_validation_precedes_parallel_invoke_and_errors_remain_ordered() -> None:
    """准备阶段只在调用线程中执行，校验失败与工具异常分别占据原始结果位置。"""
    owner = current_thread()
    validated = []
    stats = ExecutionStats()
    started = Barrier(2, timeout=5)

    class Query(LogQuery):
        """记录准备阶段处理的参数顺序。"""

        @field_validator("service")
        @classmethod
        def note(cls, service: str) -> str:
            """每次校验都必须发生在批处理调用线程。"""
            assert current_thread() is owner
            validated.append(service)
            return service

    def read(service: str) -> str:
        """实际执行前所有请求已完成准备，工作线程不会写共享统计。"""
        assert validated == ["broken", "works"] and stats.tool_call_count == 4
        assert stats.tool_execution_count == 0
        started.wait()
        if service == "broken":
            raise RuntimeError("private-marker")
        return "ok"

    tool = Probe(read)
    tool.parameters = Query
    jobs = calls("missing", "broken", "bad", "works")
    jobs[0].name = "missing"
    jobs[2].arguments = {}
    registry = ToolRegistry([tool], stats=stats)
    results = registry.execute_batch(jobs)
    assert [r.tool_call_id for r in results] == [job.tool_call_id for job in jobs]
    assert [r.error_code for r in results] == [
        "unknown_tool",
        "execution_error",
        "invalid_arguments",
        None,
    ]
    assert results[3].result == "ok" and "private-marker" not in str(results)
    assert stats.tool_execution_count == 2


def test_parallel_duplicates_on_last_step_reset_next_run() -> None:
    """跨轮按补齐默认值的参数判重，末轮执行前三次内的请求并保留全部错误。"""
    first = Message(role="assistant", tool_calls=calls("order"))
    last = Message(role="assistant", tool_calls=calls("order", "order", "order", "order"))
    last.tool_calls[0].arguments["limit"] = 10
    model = FakeLLM(first, last, first, last)
    loop = AgentLoop(
        model,
        registry=ToolRegistry([Probe(str.upper)]),
        config=AgentConfig(max_steps=2),
        context_manager=ContextManager(),
    )
    for question in ("调查一", "调查二"):
        result = loop.run(question)
        assert result.stop_reason == "max_steps"
        assert result.stats.tool_call_count == 5 and result.stats.tool_execution_count == 3
        replies = [msg.tool_result for msg in result.messages[-4:] if msg.tool_result]
        assert [r.tool_call_id for r in replies] == ["q0", "q1", "q2", "q3"]
        assert [r.error_code for r in replies] == [None, None, "duplicate_call", "duplicate_call"]


def test_queue_wait_is_excluded_from_timeout() -> None:
    """两项在途任务耗尽时限，第三项排队等到此时才开始独立计时。"""
    clock = FakeClock()
    in_flight = Barrier(2, timeout=5)
    advanced = Event()

    def run(service: str) -> str:
        """先让两个计时器同时开始，再由其中一个推进可控时钟。"""
        if service != "queued":
            in_flight.wait()
            if service == "first":
                clock.now += 30
                advanced.set()
            assert advanced.wait(5)
        return service

    stats = ExecutionStats()
    registry = ToolRegistry([Probe(run)], max_concurrency=2, stats=stats, clock=clock)
    results = registry.execute_batch(calls("first", "second", "queued"))
    assert [r.error_code for r in results] == ["tool_timeout", "tool_timeout", None]
    assert [r.result for r in results] == [None, None, "queued"]
    assert stats.tool_execution_count == stats.tool_call_count == 3


def test_interrupt_in_coordinator_stops_dispatch_and_joins_workers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """模拟调用线程在等结果时收到 Ctrl+C，未调度的请求不得进入工具。"""
    started = Barrier(3, timeout=5)
    release = Event()
    workers: dict[str, Thread] = {}
    lock = Lock()

    def block(service: str) -> str:
        """占满两个工作线程，直到调用线程收到中断。"""
        with lock:
            workers[service] = current_thread()
        started.wait()
        assert release.wait(5)
        return service

    def interrupt(*args: Any, **kwargs: Any) -> None:
        """确保两项工作都已开始，再中断结果等待。"""
        started.wait()
        release.set()
        raise KeyboardInterrupt("stop")

    monkeypatch.setattr(registry_module, "wait", interrupt)
    stats = ExecutionStats()
    registry = ToolRegistry([Probe(block)], max_concurrency=2, stats=stats)
    with pytest.raises(KeyboardInterrupt, match="stop"):
        registry.execute_batch(calls("first", "second", "queued", "never"))
    assert set(workers) == {"first", "second"}
    assert all(not thread.is_alive() for thread in workers.values())
    assert stats.tool_call_count == 4 and stats.tool_execution_count == 2


def test_worker_interrupt_during_submission(monkeypatch: pytest.MonkeyPatch) -> None:
    """首项在首批提交完之前已中断时，不再启动其他工具。"""
    entered = []
    submit = ThreadPoolExecutor.submit

    def submit_and_wait(pool: ThreadPoolExecutor, *args: Any) -> Future[Any]:
        """固定线程交错顺序，让首项先结束再交回调度线程。"""
        future = submit(pool, *args)
        assert wait([future], timeout=5).done
        return future

    def stop(service: str) -> str:
        """在第一个任务中发出中断。"""
        entered.append(service)
        raise KeyboardInterrupt("stop")

    monkeypatch.setattr(ThreadPoolExecutor, "submit", submit_and_wait)
    stats = ExecutionStats()
    registry = ToolRegistry([Probe(stop)], stats=stats)
    with pytest.raises(KeyboardInterrupt, match="stop"):
        registry.execute_batch(calls("first", "second", "third"))
    assert entered == ["first"]
    assert stats.tool_call_count == 3 and stats.tool_execution_count == 1
