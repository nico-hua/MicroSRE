"""解析本机实验流量参数，处理终端中断。"""

import argparse
import asyncio
from collections.abc import Sequence
from decimal import Decimal, InvalidOperation

from lab.traffic.runner import TrafficConfig, run_traffic


def _number(text: str) -> float:
    """只接受没有空白和分隔符的数值。"""
    if "_" in text or text != text.strip():
        raise argparse.ArgumentTypeError("请输入不含空格或分隔符的数字")
    try:
        number = Decimal(text)
        value = float(number)
    except (ValueError, InvalidOperation):
        raise argparse.ArgumentTypeError("请输入数字") from None
    # --duration 0 会持续写入订单，不允许非零数值下溢成 0。
    if value == 0 and not number.is_zero():
        raise argparse.ArgumentTypeError("数值太小，无法表示")
    return value


def _integer(text: str) -> int:
    """整数参数不得由浮点数截断得到。"""
    if "_" in text or text != text.strip():
        raise argparse.ArgumentTypeError("请输入整数")
    try:
        return int(text)
    except ValueError:
        raise argparse.ArgumentTypeError("请输入整数") from None


def parse_args(argv: Sequence[str] | None = None) -> TrafficConfig:
    """解析并检查所有参数，校验通过后才允许连接网关。"""
    defaults = TrafficConfig()
    parser = argparse.ArgumentParser(
        prog="python -m lab.traffic",
        description="持续请求本机 127.0.0.1 上的实验 Gateway，按 Ctrl+C 停止并输出汇总。",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
        allow_abbrev=False,
    )
    parser.add_argument("--rps", type=_number, default=defaults.rps, help="目标每秒请求数")
    parser.add_argument(
        "--duration", type=_number, default=defaults.duration, help="持续秒数，0 表示持续运行"
    )
    parser.add_argument(
        "--concurrency", type=_integer, default=defaults.concurrency, help="最大并发请求数"
    )
    parser.add_argument(
        "--timeout", type=_number, default=defaults.timeout, help="单次请求超时秒数"
    )
    parser.add_argument("--port", type=_integer, default=defaults.port, help="本机 Gateway 端口")
    parser.add_argument(
        "--query-ratio", type=_number, default=defaults.query_ratio, help="查单比例，范围 0 到 1"
    )
    parser.add_argument("--seed", type=_integer, default=defaults.seed, help="业务随机种子")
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
