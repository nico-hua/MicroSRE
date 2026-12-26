"""在临时目录中验证模型配置和执行限制的加载、校验及脱敏。"""

import os
from pathlib import Path

import pytest
from pydantic import AnyHttpUrl, SecretStr

from microsre.config import LLMSettings, load_execution_limits, load_llm_settings, resolve_max_steps
from microsre.llm.exceptions import LLMConfigurationError


@pytest.fixture(autouse=True)
def isolate_settings(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """隔离本机配置，设置一组完整的系统变量以发现意外覆盖或补缺。"""
    monkeypatch.chdir(tmp_path)
    for name in tuple(os.environ):
        if name.upper().startswith("LLM_"):
            monkeypatch.delenv(name)
    monkeypatch.setenv("LLM_API_KEY", "system-marker")
    monkeypatch.setenv("LLM_BASE_URL", "https://system.invalid/v1")
    monkeypatch.setenv("LLM_MODEL", "system-model")
    monkeypatch.setenv("LLM_TIMEOUT_SECONDS", "2.5")
    monkeypatch.setenv("AGENT_MAX_STEPS", "42")
    monkeypatch.setenv("AGENT_MAX_TOOL_CALLS", "43")
    monkeypatch.setenv("AGENT_MAX_TOTAL_TOKENS", "44")
    monkeypatch.setenv("AGENT_TIMEOUT_SECONDS", "45")
    monkeypatch.setenv("TOOL_TIMEOUT_SECONDS", "46")
    monkeypatch.setenv("LLM_MAX_RETRIES", "47")


def test_execution_limits_default_without_system_fallback() -> None:
    """缺少 .env 时使用执行限制的默认值，不读取系统变量或要求模型凭据。"""
    limits = load_execution_limits()
    assert limits.max_steps == 10
    assert limits.max_tool_calls == 30
    assert limits.max_total_tokens is None
    assert limits.timeout_seconds == 120.0
    assert limits.tool_timeout_seconds == 30.0
    assert limits.max_retries == 2


def test_execution_limits_from_dotenv(tmp_path: Path) -> None:
    """把文件中的计数和秒数分别解析为整数和浮点数，零次重试是有效配置。"""
    (tmp_path / ".env").write_text(
        "AGENT_MAX_STEPS=4\n"
        "AGENT_MAX_TOOL_CALLS=7\n"
        "AGENT_MAX_TOTAL_TOKENS=8192\n"
        "AGENT_TIMEOUT_SECONDS=12.5\n"
        "TOOL_TIMEOUT_SECONDS=0.25\n"
        "LLM_MAX_RETRIES=0\n"
        "LLM_TIMEOUT_SECONDS=8\n",
        encoding="utf-8-sig",
    )

    limits = load_execution_limits()
    assert limits.max_steps == 4
    assert limits.max_tool_calls == 7
    assert limits.max_total_tokens == 8192
    assert limits.timeout_seconds == 12.5
    assert limits.tool_timeout_seconds == 0.25
    assert limits.max_retries == 0


def test_cli_overrides_only_steps_and_blank_token_limit_is_disabled(tmp_path: Path) -> None:
    """轮数覆盖无效文件值时仍读取其他限制，Token 上限留空表示不限制。"""
    (tmp_path / ".env").write_text(
        "AGENT_MAX_STEPS=invalid\nAGENT_MAX_TOOL_CALLS=5\nAGENT_MAX_TOTAL_TOKENS=\n",
        encoding="utf-8",
    )
    limits = load_execution_limits(max_steps=3)
    assert limits.max_steps == 3
    assert limits.max_tool_calls == 5
    assert limits.max_total_tokens is None


@pytest.mark.parametrize(
    ("key", "value"),
    [
        ("AGENT_MAX_TOOL_CALLS", "0"),
        ("AGENT_MAX_TOOL_CALLS", "1.5"),
        ("AGENT_MAX_TOTAL_TOKENS", "0"),
        ("AGENT_MAX_TOTAL_TOKENS", "private-marker"),
        ("AGENT_TIMEOUT_SECONDS", "nan"),
        ("AGENT_TIMEOUT_SECONDS", "-1"),
        ("TOOL_TIMEOUT_SECONDS", "inf"),
        ("TOOL_TIMEOUT_SECONDS", "0"),
        ("TOOL_TIMEOUT_SECONDS", "${TOOL_TIMEOUT_SECONDS}"),
        ("LLM_MAX_RETRIES", "-1"),
        ("LLM_MAX_RETRIES", ""),
    ],
)
def test_invalid_execution_limit_names_only_the_field(tmp_path: Path, key: str, value: str) -> None:
    """指定轮数不能掩盖其他配置错误，错误提示不泄露文件内容。"""
    (tmp_path / ".env").write_text(f"{key}={value}\nLLM_API_KEY=offline-marker\n", encoding="utf-8")
    with pytest.raises(LLMConfigurationError, match=key) as caught:
        load_execution_limits(max_steps=2)
    assert "private-marker" not in str(caught.value)
    assert "offline-marker" not in str(caught.value)
    assert resolve_max_steps() == 10


def test_max_steps_defaults_without_system_fallback(tmp_path: Path) -> None:
    """文件或字段缺失时均使用默认轮数，忽略系统变量。"""
    assert resolve_max_steps() == 10
    (tmp_path / ".env").write_text("LOG_LEVEL=INFO\n", encoding="utf-8")
    assert resolve_max_steps() == 10


def test_max_steps_are_independent_of_model_settings(tmp_path: Path) -> None:
    """无需配置模型，命令行可覆盖文件中的轮数。"""
    (tmp_path / ".env").write_text("AGENT_MAX_STEPS=3\n", encoding="utf-8-sig")
    assert resolve_max_steps() == 3
    assert resolve_max_steps(cli_value=1) == 1


@pytest.mark.parametrize("cli_value", [0, -1, True])
def test_invalid_cli_max_steps_do_not_fall_back(cli_value: int, tmp_path: Path) -> None:
    """命令行已指定无效值时，不能悄悄使用文件配置。"""
    (tmp_path / ".env").write_text("AGENT_MAX_STEPS=3\n", encoding="utf-8")
    with pytest.raises(LLMConfigurationError, match="AGENT_MAX_STEPS"):
        resolve_max_steps(cli_value)
    with pytest.raises(LLMConfigurationError, match="AGENT_MAX_STEPS"):
        load_execution_limits(max_steps=cli_value)


@pytest.mark.parametrize("value", ["", "0", "-1", "2.5", "private-marker", "${AGENT_MAX_STEPS}"])
def test_invalid_dotenv_max_steps_can_be_overridden(tmp_path: Path, value: str) -> None:
    """不展开变量或回显配置值，显式命令行参数可绕过文件中的错误。"""
    (tmp_path / ".env").write_text(f"AGENT_MAX_STEPS={value}\n", encoding="utf-8")
    with pytest.raises(LLMConfigurationError, match="AGENT_MAX_STEPS") as caught:
        resolve_max_steps()
    assert "private-marker" not in str(caught.value)
    assert resolve_max_steps(2) == 2
    with pytest.raises(LLMConfigurationError, match="AGENT_MAX_STEPS"):
        load_execution_limits()


def test_only_current_dotenv_supplies_settings(tmp_path: Path) -> None:
    """四项配置均从当前目录的 .env 读取，忽略同名系统变量和无关字段。"""
    (tmp_path / ".env").write_text(
        "LLM_API_KEY=file-only-value\n"
        "LLM_BASE_URL=http://localhost:8000/v1\n"
        "LLM_MODEL=file-model\n"
        "LLM_TIMEOUT_SECONDS=4\n"
        "AGENT_MAX_STEPS=invalid\n"
        "LOG_LEVEL=INFO\n",
        encoding="utf-8",
    )

    settings = load_llm_settings()

    assert isinstance(settings, LLMSettings)
    assert settings.api_key.get_secret_value() == "file-only-value"
    assert isinstance(settings.base_url, AnyHttpUrl)
    assert str(settings.base_url) == "http://localhost:8000/v1"
    assert settings.model == "file-model"
    assert settings.timeout_seconds == 4


def test_dotenv_defaults_and_key_redaction(tmp_path: Path) -> None:
    """文件未设置超时时使用默认值，常见展示方式均隐藏密钥。"""
    marker = "offline-test-marker"
    (tmp_path / ".env").write_text(
        f"LLM_API_KEY={marker}\nLLM_BASE_URL=https://example.invalid/v1\nLLM_MODEL=test-model\n",
        encoding="utf-8",
    )

    settings = load_llm_settings()

    assert isinstance(settings.api_key, SecretStr)
    assert settings.api_key.get_secret_value() == marker
    assert settings.model == "test-model"
    assert settings.timeout_seconds == 30
    assert marker not in str(settings)
    assert marker not in repr(settings)
    assert marker not in settings.model_dump_json()


def test_missing_dotenv_rejects_system_settings() -> None:
    """即使所有系统变量均有效，缺少 .env 也必须报告配置错误。"""
    with pytest.raises(LLMConfigurationError):
        load_llm_settings()


def test_dotenv_cannot_expand_a_system_secret(tmp_path: Path) -> None:
    """禁止通过文件中的变量占位符间接读取系统凭据。"""
    (tmp_path / ".env").write_text(
        "LLM_API_KEY=${LLM_API_KEY}\nLLM_BASE_URL=https://example.invalid/v1\nLLM_MODEL=test\n",
        encoding="utf-8",
    )
    with pytest.raises(LLMConfigurationError, match="LLM_API_KEY"):
        load_llm_settings()


def test_invalid_dotenv_encoding_is_sanitized(tmp_path: Path) -> None:
    """读取失败时不应在异常中回显文件内容。"""
    (tmp_path / ".env").write_bytes(b"LLM_API_KEY=offline-marker\xff")
    with pytest.raises(LLMConfigurationError) as caught:
        load_llm_settings()
    assert "offline-marker" not in str(caught.value)
    with pytest.raises(LLMConfigurationError, match="AGENT_MAX_STEPS") as caught:
        resolve_max_steps()
    assert "offline-marker" not in str(caught.value)
    assert resolve_max_steps(1) == 1
    with pytest.raises(LLMConfigurationError) as caught:
        load_execution_limits()
    assert "offline-marker" not in str(caught.value)


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("api_key", None),
        ("base_url", None),
        ("model", None),
        ("api_key", "   "),
        ("api_key", "offline-marker\nextra"),
        ("model", "   "),
        ("base_url", "   "),
        ("base_url", "not-a-url"),
        ("base_url", "ftp://example.invalid/v1"),
        ("base_url", "https://user:offline-marker@example.invalid/v1"),
        ("base_url", "https://example.invalid/v1?key=offline-marker"),
        ("base_url", "https://example.invalid/v1#offline-marker"),
        ("timeout_seconds", "0"),
        ("timeout_seconds", "-1"),
        ("timeout_seconds", "nan"),
        ("timeout_seconds", "inf"),
    ],
)
def test_missing_or_invalid_settings(tmp_path: Path, field: str, value: str | None) -> None:
    """系统变量不能补齐或修正文件内容，错误文本和调试表示不能回显敏感值。"""
    values = {"api_key": "offline-marker", "base_url": "https://example.invalid", "model": "test"}
    if value is None:
        del values[field]
    else:
        values[field] = value
    # 用引号保留空白和换行，避免解析文件时改变待校验的值。
    lines = [f'LLM_{key.upper()}="{item}"\n' for key, item in values.items()]
    (tmp_path / ".env").write_text("".join(lines), encoding="utf-8")

    with pytest.raises(LLMConfigurationError) as error:
        load_llm_settings()

    assert "offline-marker" not in str(error.value)
    assert "offline-marker" not in repr(error.value)
