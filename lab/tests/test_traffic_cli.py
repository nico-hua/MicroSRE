"""离线验证流量命令的参数、帮助和中断退出码。"""

from unittest.mock import AsyncMock

import pytest

from lab.traffic import __main__ as cli
from lab.traffic.runner import TrafficConfig


def test_defaults_and_overrides() -> None:
    """默认值与实验说明一致，允许小数速率和零时长。"""
    assert cli.parse_args([]) == TrafficConfig(
        rps=5, duration=60, concurrency=16, timeout=10, port=18080, query_ratio=0.2, seed=42
    )
    args = (
        "--rps 0.5 --duration 0 --concurrency 1 --timeout 0.4 --port 65535 --query-ratio 1 --seed 0"
    )
    assert cli.parse_args(args.split()) == TrafficConfig(
        rps=0.5, duration=0, concurrency=1, timeout=0.4, port=65535, query_ratio=1, seed=0
    )


@pytest.mark.parametrize(
    "option,invalid",
    [
        ("rps", ("0", "-1", "nan", "inf", "1e999", "1_0")),
        ("duration", ("-0.01", "-inf", "nan", "forever", "1e-500")),
        ("concurrency", ("0", "-1", "1.5", "true")),
        ("timeout", ("0", "-1", "inf", "nan")),
        ("port", ("0", "-1", "65536", "8080.0")),
        ("query-ratio", ("-0.01", "1.01", "nan", "inf")),
        ("seed", ("0.1", "abc")),
        ("dur", ("1",)),
    ],
)
def test_invalid_options(option: str, invalid: tuple[str, ...]) -> None:
    """拒绝非有限值、越界参数、隐式截断及缩写。"""
    for value in invalid:
        with pytest.raises(SystemExit) as stopped:
            cli.parse_args([f"--{option}={value}"])
        assert stopped.value.code == 2


def test_help(capsys: pytest.CaptureFixture[str]) -> None:
    """帮助无需连接任何服务。"""
    with pytest.raises(SystemExit) as stopped:
        cli.main(["--help"])
    assert stopped.value.code == 0
    output = capsys.readouterr().out
    assert "127.0.0.1" in output and "--query-ratio" in output


def test_main_keyboard_interrupt(monkeypatch: pytest.MonkeyPatch) -> None:
    """命令行捕获取消信号，返回常用的用户中断退出码。"""
    interrupted = AsyncMock(side_effect=KeyboardInterrupt)
    monkeypatch.setattr(cli, "run_traffic", interrupted)
    assert cli.main(["--duration", "0"]) == 130
    interrupted.assert_awaited_once_with(TrafficConfig(duration=0))


def test_main_passes_config_to_runner(monkeypatch: pytest.MonkeyPatch) -> None:
    """合法命令只启动一次，按配置结束后返回成功。"""
    run = AsyncMock()
    monkeypatch.setattr(cli, "run_traffic", run)
    assert cli.main(["--duration", "0.1", "--port", "18081"]) == 0
    run.assert_awaited_once_with(TrafficConfig(duration=0.1, port=18081))
