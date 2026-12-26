"""解析本机实验流量参数，处理终端中断。"""

import argparse
import asyncio
from collections.abc import Sequence

from lab.traffic.arguments import add_traffic_arguments, integer, number
from lab.traffic.runner import TrafficConfig, run_traffic


def parse_args(argv: Sequence[str] | None = None) -> TrafficConfig:
    """解析并检查所有参数，校验通过后才允许连接网关。"""
    defaults = TrafficConfig()
    parser = argparse.ArgumentParser(
        prog="python -m lab.traffic",
        description="持续请求本机 127.0.0.1 上的实验 Gateway，按 Ctrl+C 停止并输出汇总。",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
        allow_abbrev=False,
    )
    add_traffic_arguments(parser)
    parser.add_argument(
        "--duration", type=number, default=defaults.duration, help="持续秒数，0 表示持续运行"
    )
    parser.add_argument("--timeout", type=number, default=defaults.timeout, help="单次请求超时秒数")
    parser.add_argument("--port", type=integer, default=defaults.port, help="本机 Gateway 端口")
    args = parser.parse_args(argv)
    try:
        return TrafficConfig(**vars(args))
    except ValueError as exc:
        parser.error(str(exc))


def main(argv: Sequence[str] | None = None) -> int:
    """运行流量命令，首次中断由 asyncio 取消主任务并执行清理。"""
    config = parse_args(argv)
    try:
        asyncio.run(run_traffic(config))
    except KeyboardInterrupt:
        return 130
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
