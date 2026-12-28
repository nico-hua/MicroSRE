"""只有显式传入命令行开关才允许执行真实模型测试。"""

from pathlib import Path

import pytest


@pytest.fixture(autouse=True)
def isolate_workspace(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, request: pytest.FixtureRequest
) -> None:
    """离线用例使用各自的临时工作目录，在线用例单独注入临时会话目录。"""
    if request.path.name != "test_llm_live.py":
        monkeypatch.chdir(tmp_path)


def pytest_addoption(parser: pytest.Parser) -> None:
    """注册在线模型测试的独立开关。"""
    parser.addoption(
        "--run-llm-live",
        action="store_true",
        default=False,
        help="允许向配置的真实模型服务发送测试请求，可能产生费用",
    )
