"""列出演练或在指定的本机独立项目上执行一个场景。"""

import argparse
import asyncio
import sys
from collections.abc import Sequence

from lab.scenarios.definitions import SCENARIOS, Plan
from lab.scenarios.report import PHASES, Report
from lab.scenarios.runner import RUNS, ReportWriteError, run_scenario
from lab.traffic.arguments import add_traffic_arguments, number
from lab.traffic.runner import TrafficConfig


def parse_args(argv: Sequence[str] | None = None) -> Plan | None:
    """解析场景白名单及流量参数，不接受任意服务、Compose 文件或网关地址。"""
    parser = argparse.ArgumentParser(
        prog="python -m lab.scenarios", description="本机微服务故障演练", allow_abbrev=False
    )
    commands = parser.add_subparsers(dest="action", required=True)
    commands.add_parser("list", help="列出支持的场景")
    run = commands.add_parser(
        "run",
        help="在已启动的独立实验项目上演练",
        description="基线、故障和恢复阶段共用一次流量运行，查单比例必须在 0 与 1 之间。",
        allow_abbrev=False,
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    run.add_argument("scenario", choices=SCENARIOS)
    run.add_argument("--project", required=True, action="append", help="独立实验 Compose 项目名")
    for name, label in PHASES.items():
        run.add_argument(f"--{name}-seconds", type=number, default=60, help=f"{label}阶段秒数")
    add_traffic_arguments(run)
    args = parser.parse_args(argv)
    if args.action == "list":
        return None
    # argparse 默认使用最后一个值，演练目标不能被后续同名选项悄悄替换。
    if len(args.project) != 1:
        run.error("只能指定一次 --project")
    try:
        traffic = TrafficConfig(
            duration=0,
            rps=args.rps,
            concurrency=args.concurrency,
            query_ratio=args.query_ratio,
            seed=args.seed,
        )
        return Plan(
            args.project[0],
            args.scenario,
            traffic,
            args.normal_seconds,
            args.fault_seconds,
            args.recovery_seconds,
        )
    except ValueError as exc:
        run.error(str(exc))


def _summary(report: Report) -> None:
    """输出分接口成功数、请求数和耗时，保留无样本与未执行的区别。"""
    if report.manual_command:
        print(f"{report.message}，在仓库根目录执行\n{report.manual_command}", file=sys.stderr)
    print(f"预期表现  {report.plan.scenario.expected}")
    for name, label in {**PHASES, "transition": "切换和收尾"}.items():
        window = report.transition if name == "transition" else report.phases[name]
        if name != "transition" and window.started_at is None:
            print(f"{label}  未执行")
            continue
        print(f"{label}  并发跳过={window.skipped}")
        for title, samples in (("结账", window.checkout), ("查单", window.query)):
            stats = samples.stats
            if stats.count:
                print(stats.format_report(title, window.seconds or 0))
            else:
                print(f"{title}  无样本")
    print(f"状态={report.status}  {report.message}")
    print(f"报告  {RUNS / (report.run_id + '.json')}")


def main(argv: Sequence[str] | None = None) -> int:
    """提供稳定的命令退出码，列出场景时无需启动 Docker。"""
    plan = parse_args(argv)
    if plan is None:
        for name, scenario in SCENARIOS.items():
            print(f"{name}  {scenario.description}  预期{scenario.expected}")
        return 0
    print(f"项目={plan.project}  {plan.name}  {plan.scenario.description}", flush=True)
    try:
        report = asyncio.run(run_scenario(plan))
    except KeyboardInterrupt:
        return 130
    except OSError as exc:
        if isinstance(exc, ReportWriteError) and exc.manual_command:
            print(f"请核对原项目并手动恢复服务\n{exc.manual_command}", file=sys.stderr)
        print("无法创建或写入 lab/runs 下的报告，请检查目录和权限", file=sys.stderr)
        return 1
    _summary(report)
    return {"completed": 0, "interrupted": 130}.get(report.status, 1)


if __name__ == "__main__":
    raise SystemExit(main())
