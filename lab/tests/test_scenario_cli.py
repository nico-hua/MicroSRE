"""离线验证演练命令的白名单、参数、终端提示及退出码。"""

from unittest.mock import AsyncMock

import pytest

from lab.scenarios import __main__ as cli
from lab.scenarios.compose import Compose
from lab.scenarios.definitions import Plan
from lab.scenarios.report import Report
from lab.traffic.runner import TrafficConfig

PROJECT = "microsre-traffic-37"
RUN = ["run", "redis-down", "--project", PROJECT]


@pytest.fixture
def execute(monkeypatch: pytest.MonkeyPatch) -> AsyncMock:
    """替换 CLI 实际调用的调度入口，所有用例均不运行 Docker 或写入报告。"""
    mock = AsyncMock()
    monkeypatch.setattr(cli, "run_scenario", mock)
    return mock


def test_list_and_warning(execute: AsyncMock, capsys: pytest.CaptureFixture[str]) -> None:
    """列表中只出现三项白名单，提前说明 Redis 停机会丢失回执。"""
    assert cli.main(["list"]) == 0
    output = capsys.readouterr()
    lines = output.out.splitlines()
    assert len(lines) == 3
    assert {line.split()[0] for line in lines} == {"redis-down", "postgres-down", "payment-down"}
    assert "丢失临时支付回执" in output.out and not output.err
    execute.assert_not_called()


@pytest.mark.parametrize(
    "name,target,query_fails",
    [
        ("redis-down", "redis", False),
        ("postgres-down", "postgres", True),
        ("payment-down", "payment", False),
    ],
)
def test_scenario_defaults(name: str, target: str, query_fails: bool) -> None:
    """默认设置为连续流量、三个一分钟窗口，只有 PostgreSQL 停机会影响查单。"""
    plan = cli.parse_args(["run", name, "--project", PROJECT])
    assert plan is not None and plan.project == PROJECT and plan.name == name
    assert plan.scenario.target == target and plan.scenario.query_fails is query_fails
    assert plan.traffic == TrafficConfig(duration=0)
    assert (plan.normal_seconds, plan.fault_seconds, plan.recovery_seconds) == (60, 60, 60)


def test_overrides() -> None:
    """各阶段可单独指定时长，流量参数沿用原有类型和种子语义。"""
    args = (
        "--normal-seconds 1.5 --fault-seconds 2 --recovery-seconds 3 "
        "--rps 0.5 --concurrency 1 --query-ratio 0.95 --seed 0"
    )
    assert cli.parse_args([*RUN, *args.split()]) == Plan(
        PROJECT,
        "redis-down",
        TrafficConfig(duration=0, rps=0.5, concurrency=1, query_ratio=0.95, seed=0),
        normal_seconds=1.5,
        fault_seconds=2,
        recovery_seconds=3,
    )


def test_plan_also_enforces_whitelist() -> None:
    """即使绕过 argparse 直接创建计划，也不能传入容器名或任意命令。"""
    for name in ("gateway-down", "redis", "payment-1", "redis-down;echo"):
        with pytest.raises(ValueError):
            Plan(PROJECT, name)


@pytest.mark.parametrize(
    "args",
    [
        [],
        ["run", "redis-down"],
        ["run", "redis-down", "--project", "microsre-lab"],
        [*RUN, "--project=other-lab"],
        ["run", "payment-down", "--project", "demo;echo"],
        ["run", "redis", "--project", PROJECT],
        ["run", "gateway-down", "--project", PROJECT],
        [*RUN, "postgres-down"],
        [*RUN, "--port", "18080"],
        [*RUN, "--file", "other.yaml"],
        [*RUN, "--target", "payment"],
        [*RUN, "--command", "stop"],
        [*RUN, "--normal", "1"],
    ],
)
def test_reject_unsafe_or_ambiguous_commands(execute: AsyncMock, args: list[str]) -> None:
    """必须显式指定独立项目和单一场景，禁止覆盖目标、网关、配置或命令。"""
    with pytest.raises(SystemExit) as error:
        cli.main(args)
    assert error.value.code == 2
    execute.assert_not_called()


@pytest.mark.parametrize(
    "key,invalid",
    [
        ("normal-seconds", ("0", "-2", "inf")),
        ("fault-seconds", ("0", "nan", "1e999")),
        ("recovery-seconds", ("0", "-inf", "1e-600")),
        ("rps", ("0", "-1", "nan")),
        ("concurrency", ("0", "2.5", "true")),
        ("query-ratio", ("-0.1", "0", "1", "1.1", "nan")),
        ("seed", ("2.5", "true")),
    ],
)
def test_invalid_numbers(execute: AsyncMock, key: str, invalid: tuple[str, ...]) -> None:
    """稳定窗口与 RPS 均为有限正数，查单比例必须允许两种请求。"""
    for value in invalid:
        with pytest.raises(SystemExit) as error:
            cli.main([*RUN, f"--{key}={value}"])
        assert error.value.code == 2
    execute.assert_not_called()


@pytest.mark.parametrize(
    "status,code", [("completed", 0), ("failed", 1), ("interrupted", 130), ("restore_failed", 1)]
)
def test_report_exit_code(
    execute: AsyncMock, capsys: pytest.CaptureFixture[str], status: str, code: int
) -> None:
    """显示场景、执行结果和报告路径，仅恢复失败时向 stderr 输出手动恢复命令。"""
    plan = Plan(PROJECT, "redis-down")
    report = Report(plan, "run37", lambda: 0.0)
    report.status = status
    if status == "restore_failed":
        report.manual_command = Compose(PROJECT, "redis").manual_command
        report.message = "无法确认恢复"
        with report.phase("normal"):
            report.phases["normal"].checkout.stats.record(5.0, 200, None)
    execute.return_value = report
    assert cli.main(RUN) == code
    execute.assert_awaited_once_with(plan)
    output = capsys.readouterr()
    assert "丢失临时支付回执" in output.out
    assert f"状态={status}" in output.out and "run37.json" in output.out
    if status == "restore_failed":
        assert "结账  完成=1" in output.out
        assert "查单  无样本" in output.out and "故障  未执行" in output.out
        assert "无法确认恢复" in output.err
        assert f"-f lab/compose.yaml -p {PROJECT} start redis" in output.err
    else:
        assert not output.err


def test_interruption_and_report_io_error(
    execute: AsyncMock, capsys: pytest.CaptureFixture[str]
) -> None:
    """中断采用 130，报告写入失败不展示底层异常原文。"""
    execute.side_effect = KeyboardInterrupt
    assert cli.main(RUN) == 130
    execute.side_effect = OSError("private-marker")
    assert cli.main(RUN) == 1
    output = capsys.readouterr()
    assert "报告" in output.err and "private-marker" not in output.out + output.err
