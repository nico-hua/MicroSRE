"""只有显式传入命令行开关才允许执行真实模型测试。"""

import pytest


def pytest_addoption(parser: pytest.Parser) -> None:
    """注册在线模型测试的独立开关。"""
    parser.addoption(
        "--run-llm-live",
        action="store_true",
        default=False,
        help="允许向配置的真实模型服务发送测试请求，可能产生费用",
    )
