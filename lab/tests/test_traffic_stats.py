"""离线检查统计口径、最近秩分位数与蓄水池抽样。"""

import random
from unittest.mock import Mock, call

import pytest

from lab.traffic.stats import TrafficStats


def test_completed_requests_and_statuses_are_counted_separately() -> None:
    """无效的 200 同时计入状态码和失败，未取得响应的请求只计入失败。"""
    stats = TrafficStats()
    stats.skipped += 3
    stats.record("checkout", 20, 200, None)
    stats.record("checkout", 10, 503, "http")
    stats.record("checkout", 30, 200, "invalid")
    stats.record("checkout", 40, None, "connection")
    stats.record("checkout", 50, None, "timeout")
    stats.record("checkout", 60, None, "cancelled")
    stats.record("query", 5, 200, None)

    assert stats.checkout.count == 6
    assert stats.checkout.failures == 5
    assert stats.checkout.statuses == {200: 2, 503: 1}
    assert stats.checkout.errors == {
        "http": 1,
        "timeout": 1,
        "connection": 1,
        "invalid": 1,
        "cancelled": 1,
    }
    assert stats.query.count == 1 and stats.query.failures == 0
    assert stats.query.statuses == {200: 1}
    report = stats.format_report("本窗口", 2)
    assert "本窗口" in report and "时长=2.00s" in report and "并发跳过=3" in report
    checkout, query = report.split("查单 GET /orders/{order_id}")
    assert "结账 POST /checkout" in checkout
    assert "完成=6 成功=1 失败=5 成功率=16.67% RPS=3.00" in checkout
    assert "平均=35.00 P95=60.00 P99=60.00" in checkout
    assert "200=2 503=1" in checkout
    assert "HTTP=1 超时=1 连接=1 无效响应=1 取消=1" in checkout
    assert "完成=1 成功=1 失败=0 成功率=100.00% RPS=0.50" in query
    assert "平均=5.00 P95=5.00 P99=5.00" in query


def test_nearest_rank_uses_sorted_latencies_without_interpolation() -> None:
    """精确边界选取从一开始的秩，非整数位置向上取整。"""
    stats = TrafficStats()
    for elapsed in range(100, 0, -1):
        stats.record("query", elapsed, 200, None)
    assert stats.query.latency_ms() == {"mean": 50.5, "p95": 95, "p99": 99}
    assert "平均=50.50 P95=95.00 P99=99.00" in stats.format_report("累计", 10)
    stats.record("query", 101, None, "timeout")
    assert "平均=51.00 P95=96.00 P99=100.00" in stats.format_report("累计", 10)


@pytest.mark.parametrize("seconds", [0.0, 2.0])
def test_empty_window_and_zero_duration(seconds: float) -> None:
    """空窗口没有成功率或延迟，零时长不能计算完成速率。"""
    stats = TrafficStats()
    stats.record("checkout", 0, 409, "http")
    checkout, query = stats.format_report("累计", seconds).split("查单 GET /orders/{order_id}")
    assert "成功率=0.00%" in checkout and "平均=0.00" in checkout
    assert "完成=0 成功=0 失败=0 成功率=-" in query
    assert "平均=- P95=- P99=-" in query
    assert stats.query.latency_ms() == {"mean": None, "p95": None, "p99": None}
    if seconds:
        assert "RPS=0.50" in checkout and "RPS=0.00" in query
    else:
        assert "RPS=-" in checkout and "RPS=-" in query


def test_reservoir_only_affects_percentiles(monkeypatch: pytest.MonkeyPatch) -> None:
    """覆盖替换和舍弃两条路径，抽样不改变全量指标或业务随机序列。"""
    before = random.getstate()
    stats = TrafficStats()
    draw = Mock(side_effect=[0, 4097])
    monkeypatch.setattr(stats.checkout._rng, "randrange", draw)
    for _ in range(4096):
        stats.record("checkout", 1, 200, None)
    assert "抽样" not in stats.format_report("累计", 1)
    stats.record("checkout", 4098, None, "timeout")
    stats.record("checkout", 4098, 503, "http")

    assert draw.call_args_list == [call(4097), call(4098)]
    assert len(stats.checkout._samples) == 4096
    assert stats.checkout._samples.count(4098) == 1
    report = stats.format_report("累计", 1)
    assert "完成=4098 成功=4096 失败=2" in report and "RPS=4098.00" in report
    assert "平均=3.00 P95=1.00 P99=1.00" in report
    assert report.count("抽样估计") == 1
    for _ in range(4097):
        stats.record("query", 5, 200, None)
    assert len(stats.query._samples) == 4096
    assert random.getstate() == before
