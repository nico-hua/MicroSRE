"""验证服务启动入口和配置快照的边界。"""

from pathlib import Path
from unittest.mock import patch

import pytest
from dotenv import dotenv_values

from microsre.cli.main import main
from microsre.config import APISettings, load_config
from microsre.config.tools import load_tool_settings

ENV = "LLM_API_KEY=offline\nLLM_MODEL=local\nLLM_BASE_URL=https://model.invalid/v1\n"


@pytest.mark.parametrize(
    "args",
    [
        [],
        ["ask", "hello"],
        ["clear"],
        ["tools", "list"],
        ["start", "--verbose"],
        ["start", "--max-steps", "1"],
    ],
)
def test_only_start(args: list[str]) -> None:
    """已废弃的命令和参数在读取配置前拒绝。"""
    with (
        patch("microsre.cli.main.load_config", side_effect=AssertionError),
        pytest.raises(SystemExit) as caught,
    ):
        main(args)
    assert caught.value.code == 2


def test_start_loads_files_once(monkeypatch: pytest.MonkeyPatch) -> None:
    """每个文件只读取一次，默认服务不接受进程环境覆盖。"""
    monkeypatch.setenv("API_HOST", "0.0.0.0")
    monkeypatch.setenv("API_PORT", "65535")
    Path(".env").write_text(ENV + "AGENT_MAX_STEPS=7\nLLM_MAX_RETRIES=0\n", encoding="utf-8")
    Path("tools.toml").write_text("[tools]\nbuiltin=[]", encoding="utf-8")
    with (
        patch("microsre.config.loader.dotenv_values", wraps=dotenv_values) as read_env,
        patch("microsre.config.load_tool_settings", wraps=load_tool_settings) as read_toml,
        patch("microsre.cli.application.uvicorn.run") as serve,
        patch("microsre.cli.application.OpenAICompatibleClient") as model,
    ):
        assert main(["start"]) == 0
    read_env.assert_called_once_with(".env", encoding="utf-8-sig", interpolate=False)
    read_toml.assert_called_once_with()
    assert model.call_args.kwargs["settings"].max_retries == 0
    model.return_value.__exit__.assert_called_once()
    assert serve.call_args.kwargs == dict(host="127.0.0.1", port=8000, workers=1, access_log=False)


@pytest.mark.parametrize(
    "setting",
    [
        "API_PORT=0",
        "API_PORT=65536",
        "API_PORT=true",
        "API_PORT=4.5",
        "API_PORT=${PORT}",
        "API_HOST=",
        "API_HOST=https://private-marker",
    ],
)
def test_invalid_config_before_open(setting: str, capsys: pytest.CaptureFixture) -> None:
    """参数名称可以反馈，原文及凭据不可泄露。"""
    Path(".env").write_text(ENV + setting, encoding="utf-8")
    with patch("microsre.cli.application.OpenAICompatibleClient") as factory:
        assert main(["start"]) == 2
        factory.assert_not_called()
    err = capsys.readouterr().err
    assert setting.split("=")[0] in err and "private-marker" not in err and "offline" not in err


def test_custom_binding_and_invalid_tools() -> None:
    """服务监听配置仅来自文件，非法工具清单也要在初始化之前拒绝。"""
    Path(".env").write_text(ENV + "API_PORT=65535\nAPI_HOST=::1\n", encoding="utf-8")
    assert load_config().api == APISettings(host="::1", port=65535)
    Path("tools.toml").write_text('[tools]\nbuiltin=["unknown"]', encoding="utf-8")
    with patch("microsre.cli.application.OpenAICompatibleClient") as factory:
        assert main(["start"]) == 2
        factory.assert_not_called()


@pytest.mark.parametrize(("error", "code"), [(KeyboardInterrupt, 130), (RuntimeError, 1)])
def test_shutdown_releases_model(
    error: type[BaseException], code: int, capsys: pytest.CaptureFixture
) -> None:
    """服务运行中退出时归还模型连接且不打印原异常。"""
    Path(".env").write_text(ENV, encoding="utf-8")
    with (
        patch("microsre.cli.application.OpenAICompatibleClient") as model,
        patch("microsre.cli.application.uvicorn.run", side_effect=error("private-marker")),
    ):
        assert main(["start"]) == code
    model.return_value.__exit__.assert_called_once()
    assert "private-marker" not in capsys.readouterr().err
