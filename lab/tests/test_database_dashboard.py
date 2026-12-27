"""离线核对数据库仪表盘的数据源、指标选择和缺失样本处理。"""

import json
import re
from pathlib import Path
from typing import Any

_DASHBOARDS = Path(__file__).resolve().parents[1] / "observability/grafana/dashboards"


def _dashboard() -> dict[str, Any]:
    """直接读取 Grafana 实际挂载的文件，避免用测试副本代替发布配置。"""
    return json.loads((_DASHBOARDS / "microsre-databases.json").read_text(encoding="utf-8"))


def test_database_dashboard_provisioning() -> None:
    """仪表盘有独立入口，面板绑定现有 Prometheus，布局在 24 列内且互不遮挡。"""
    dashboard = _dashboard()
    assert dashboard["uid"] == "microsre-databases"
    assert dashboard["title"] == "MicroSRE Databases"
    panels = dashboard["panels"]
    assert len({panel["id"] for panel in panels}) == len(panels)
    occupied: set[tuple[int, int]] = set()
    for panel in panels:
        assert panel["datasource"] == {"type": "prometheus", "uid": "prometheus"}
        targets = panel["targets"]
        assert targets and len({target["refId"] for target in targets}) == len(targets)
        pos = panel["gridPos"]
        x, y, w, h = pos["x"], pos["y"], pos["w"], pos["h"]
        assert 0 <= x < x + w <= 24 and 0 <= y < y + h
        cells = {(i, j) for i in range(x, x + w) for j in range(y, y + h)}
        assert occupied.isdisjoint(cells)
        occupied.update(cells)


def test_scrape_and_database_status_are_independent() -> None:
    """即时卡和时间轴分别展示抓取与连接状态，抓取失败时连接状态应未知。"""
    panels = _dashboard()["panels"]
    current = set()
    history = set()
    for panel in panels:
        if panel["type"] not in ("stat", "state-timeline"):
            continue
        defaults = panel["fieldConfig"]["defaults"]
        assert defaults["noValue"] == "未知"
        mapping = defaults["mappings"][0]["options"]
        assert mapping["0"]["color"] == "red" and mapping["1"]["color"] == "green"
        for target in panel["targets"]:
            if panel["type"] == "stat":
                assert target["instant"] and not target["range"]
                current.add(target["expr"])
            else:
                assert target["range"] and not defaults["custom"]["spanNulls"]
                history.add(target["expr"])

    assert current == history
    for job, metric in [("postgres-exporter", "pg_up"), ("redis-exporter", "redis_up")]:
        up = f'up{{job="{job}"}}'
        assert up in current
        assert f'{metric}{{job="{job}"}} and on (job, instance) ({up} == 1)' in current


def test_metric_types_and_missing_samples() -> None:
    """只对计数器取速率，过滤零分母和不可达窗口，缺失观测不得补零。"""
    gauges = {
        "pg_stat_database_numbackends",
        "pg_settings_max_connections",
        "pg_locks_count",
        "redis_connected_clients",
        "redis_blocked_clients",
        "redis_memory_used_bytes",
    }
    counters = {
        "pg_stat_database_xact_commit",
        "pg_stat_database_xact_rollback",
        "pg_stat_database_deadlocks",
        "pg_stat_database_blks_hit",
        "pg_stat_database_blks_read",
        "redis_commands_processed_total",
        "redis_evicted_keys_total",
        "redis_rejected_connections_total",
        "redis_keyspace_hits_total",
        "redis_keyspace_misses_total",
    }
    observed = set()
    for panel in _dashboard()["panels"]:
        if panel["type"] != "timeseries":
            continue
        defaults = panel["fieldConfig"]["defaults"]
        assert not defaults["custom"]["spanNulls"]
        for target in panel["targets"]:
            expr = target["expr"]
            assert "vector(0)" not in expr and "or 0" not in expr
            assert "and on (job, instance)" in expr
            job, status = (
                ("postgres-exporter", "pg_up") if "pg_" in expr else ("redis-exporter", "redis_up")
            )
            assert f'{status}{{job="{job}"}} == 1' in expr
            metrics = set(re.findall(r"\b(\w+)\{", expr)) - {status}
            observed.update(metrics)
            for metric in metrics:
                assert f'{metric}{{job="{job}"' in expr
                if metric.startswith("pg_stat_database_") or metric == "pg_locks_count":
                    assert 'datname="microsre"' in expr
                if metric == "pg_settings_max_connections":
                    assert "datname" not in expr
                if metric in counters:
                    assert f"rate({metric}{{" in expr and "[30s]" in expr
                if metric in gauges:
                    assert f"rate({metric}{{" not in expr
            if "/" in expr:
                assert "> 0" in expr and "bool" not in expr
                assert defaults["unit"] == "percent" and "100 *" in expr
            if "redis_memory_used_bytes" in expr:
                assert defaults["unit"] == "bytes"
    assert gauges | counters <= observed
