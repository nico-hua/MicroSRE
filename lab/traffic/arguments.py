"""本机流量命令和故障演练共用的参数及数值解析规则。"""

import argparse
from decimal import Decimal, InvalidOperation

from lab.traffic.runner import TrafficConfig


def number(text: str) -> float:
    """只接受没有空白和分隔符的数值。"""
    if "_" in text or text != text.strip():
        raise argparse.ArgumentTypeError("请输入不含空格或分隔符的数字")
    try:
        decimal = Decimal(text)
        value = float(decimal)
    except (ValueError, InvalidOperation):
        raise argparse.ArgumentTypeError("请输入数字") from None
    # --duration 0 会持续写入订单，不允许非零数值下溢成 0。
    if value == 0 and not decimal.is_zero():
        raise argparse.ArgumentTypeError("数值太小，无法表示")
    return value


def integer(text: str) -> int:
    """整数参数不得由浮点数截断得到。"""
    if "_" in text or text != text.strip():
        raise argparse.ArgumentTypeError("请输入整数")
    try:
        return int(text)
    except ValueError:
        raise argparse.ArgumentTypeError("请输入整数") from None


def add_traffic_arguments(parser: argparse.ArgumentParser) -> None:
    """添加混合流量的共同参数，数值范围统一由 TrafficConfig 校验。"""
    defaults = TrafficConfig()
    parser.add_argument("--rps", type=number, default=defaults.rps, help="目标每秒请求数")
    parser.add_argument(
        "--concurrency", type=integer, default=defaults.concurrency, help="最大并发请求数"
    )
    parser.add_argument(
        "--query-ratio", type=number, default=defaults.query_ratio, help="查单比例，范围 0 到 1"
    )
    parser.add_argument("--seed", type=integer, default=defaults.seed, help="业务随机种子")
