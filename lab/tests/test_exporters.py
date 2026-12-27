"""离线核对实验配置，不解析本地 .env，不启动服务。"""

import re
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

import pytest
import yaml

_LAB = Path(__file__).resolve().parents[1]
_EXPORTERS = {
    "postgres-exporter": "prometheuscommunity/postgres-exporter",
    "redis-exporter": "oliver006/redis_exporter",
}
_TARGETS = {
    "microsre": {"gateway:8000", "order:8000", "payment:8000"},
    "postgres-exporter": {"postgres-exporter:9187"},
    "redis-exporter": {"redis-exporter:9121"},
}


def _read_config(path: Path) -> dict[str, Any]:
    """按 YAML 语义展开锚点与合并字段，检查实际的服务配置。"""
    config = yaml.safe_load(path.read_text(encoding="utf-8"))
    assert isinstance(config, dict)
    return config


def test_network_boundaries_and_dependencies() -> None:
    """每个 Exporter 仅连接自己的数据库网段和监控网段，业务不等待监控。"""
    compose = _read_config(_LAB / "compose.yaml")
    services = compose["services"]
    for network in ("orders", "payments", "monitoring"):
        assert compose["networks"][network]["internal"] is True

    assert set(services["prometheus"]["networks"]) == {"default", "monitoring"}
    for database, network in (("postgres", "orders"), ("redis", "payments")):
        exporter = f"{database}-exporter"
        assert set(services[database]["networks"]) == {network}
        assert set(services[exporter]["networks"]) == {network, "monitoring"}
        for name in (database, exporter):
            assert not services[name].get("ports")
            assert "network_mode" not in services[name]
    for name in ("gateway", "order", "payment", "postgres", "redis", "prometheus"):
        assert _EXPORTERS.keys().isdisjoint(services[name].get("depends_on", {}))


def test_scrape_targets_and_timeouts() -> None:
    """按 Job 名检查全部目标和有效时限，防止覆盖业务抓取配置。"""
    config = _read_config(_LAB / "observability/prometheus/prometheus.yml")
    jobs = config["scrape_configs"]
    assert len(jobs) == len(_TARGETS)
    assert {job["job_name"] for job in jobs} == set(_TARGETS)
    for job in jobs:
        targets = [target for group in job["static_configs"] for target in group["targets"]]
        assert sorted(targets) == sorted(_TARGETS[job["job_name"]])
        assert job.get("metrics_path", "/metrics") == "/metrics"
        assert job.get("scrape_interval", config["global"]["scrape_interval"]) == "5s"
        assert job.get("scrape_timeout", config["global"]["scrape_timeout"]) == "4s"


@pytest.mark.parametrize("name", _EXPORTERS)
def test_metric_and_label_allowlists(name: str) -> None:
    """对真实抓取规则送入正反样本，检查业务所需指标和敏感标签的边界。"""
    config = _read_config(_LAB / "observability/prometheus/prometheus.yml")
    job = next(item for item in config["scrape_configs"] if item["job_name"] == name)
    rules = {rule["action"]: rule for rule in job["metric_relabel_configs"]}
    assert rules["keep"]["source_labels"] == ["__name__"]
    metric = re.compile(rules["keep"]["regex"])
    label = re.compile(rules["labelkeep"]["regex"])
    labels = {"__name__", "job", "instance"}
    if name == "postgres-exporter":
        labels.update({"datname", "mode"})
        metrics = {
            "pg_up",
            "pg_locks_count",
            "pg_settings_max_connections",
            "pg_stat_database_numbackends",
            "pg_stat_database_blks_hit",
            "pg_stat_database_blks_read",
            "pg_stat_database_deadlocks",
            "pg_stat_database_xact_commit",
            "pg_stat_database_xact_rollback",
        }
        excluded = {"pg_stat_statements_calls_total", "pg_stat_user_tables_n_live_tup"}
    else:
        metrics = {
            "redis_up",
            "redis_connected_clients",
            "redis_blocked_clients",
            "redis_memory_used_bytes",
            "redis_commands_processed_total",
            "redis_evicted_keys_total",
            "redis_keyspace_hits_total",
            "redis_keyspace_misses_total",
            "redis_rejected_connections_total",
        }
        excluded = {
            "redis_exporter_last_scrape_error",
            "redis_key_size",
            "redis_connected_clients_details",
        }

    # Prometheus 对重标记正则使用整串匹配，不能把前缀命中当作保留该指标。
    assert {key for key in metrics | excluded if metric.fullmatch(key)} == metrics
    candidates = labels | {"err", "error", "server", "query", "key", "client", "datname", "mode"}
    assert {key for key in candidates if label.fullmatch(key)} == labels


@pytest.mark.parametrize("name,repository", _EXPORTERS.items())
def test_exporter_version_and_port(name: str, repository: str) -> None:
    """镜像固定到明确版本，监听端口与抓取目标匹配。"""
    exporter = _read_config(_LAB / "compose.yaml")["services"][name]
    image = exporter["image"]
    assert image.rsplit(":", 1)[0] in {
        repository,
        f"docker.io/{repository}",
        f"quay.io/{repository}",
    }
    assert re.search(r":v?[0-9]+\.[0-9]+\.[0-9]+(?:-alpine)?$", image)
    (target,) = _TARGETS[name]
    assert f"--web.listen-address=:{target.split(':')[1]}" in exporter["command"]


def test_monitor_credentials_and_collectors() -> None:
    """独立账号通过只读卷获取口令，关闭语句采集，超时早于 Prometheus 抓取截止。"""
    services = _read_config(_LAB / "compose.yaml")["services"]
    database = services["postgres"]
    exporter = services["postgres-exporter"]
    env = exporter["environment"]
    assert env["DATA_SOURCE_USER"] != database["environment"]["POSTGRES_USER"]
    assert "DATA_SOURCE_PASS" not in env and "DATA_SOURCE_NAME" not in env
    assert env["DATA_SOURCE_PASS_FILE"] == "/run/pgmonitor/password"
    assert "pgmonitor:/run/pgmonitor:ro" in exporter["volumes"]
    assert "pgmonitor:/run/pgmonitor" in database["volumes"]
    assert database["post_start"]
    assert "--no-collector.stat_statements" in exporter["command"]
    endpoint = urlsplit("//" + env["DATA_SOURCE_URI"])
    assert endpoint.netloc == "postgres:5432"
    assert int(parse_qs(endpoint.query)["connect_timeout"][0]) in range(1, 4)
    assert re.fullmatch("[1-3]s", env["PG_EXPORTER_COLLECTION_TIMEOUT"])


def test_redis_collection_scope() -> None:
    """防止打开键扫描、键值导出或客户端明细。"""
    exporter = _read_config(_LAB / "compose.yaml")["services"]["redis-exporter"]
    options = exporter["command"]
    assert "--redis.addr=redis://redis:6379" in options
    assert any(re.fullmatch("--connection-timeout=[1-3]s", flag) for flag in options)
    assert "--disable-exporting-key-values" in options
    assert "--export-client-list=false" in options
    assert "--export-client-port=false" in options
    assert not any(flag.startswith(("--check-keys", "--check-single-keys")) for flag in options)


def test_scenario_uses_no_new_required_environment() -> None:
    """演练不会加载 .env，解析 Compose 时仅提供已有业务密码占位符。"""
    source = (_LAB / "compose.yaml").read_text(encoding="utf-8")
    required = re.findall(r"(?<!\$)\$\{(\w+):?\?", source)
    assert set(required) == {"LAB_POSTGRES_PASSWORD"}
