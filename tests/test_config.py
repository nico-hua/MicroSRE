"""在临时目录中验证模型配置加载、校验和脱敏。"""

import os
from pathlib import Path

import pytest
from pydantic import AnyHttpUrl, SecretStr

from microsre.config import LLMSettings, load_llm_settings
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


def test_only_current_dotenv_supplies_settings(tmp_path: Path) -> None:
    """四项配置均从当前目录的 .env 读取，忽略同名系统变量和无关字段。"""
    (tmp_path / ".env").write_text(
        "LLM_API_KEY=file-only-value\n"
        "LLM_BASE_URL=http://localhost:8000/v1\n"
        "LLM_MODEL=file-model\n"
        "LLM_TIMEOUT_SECONDS=4\n"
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
