"""在临时目录中验证模型配置和调查轮数的加载、校验及脱敏。"""

import os
from pathlib import Path

import pytest
from pydantic import AnyHttpUrl, SecretStr

from microsre.config import LLMSettings, load_config
from microsre.config.agent import parse_agent_config
from microsre.config.loader import read_dotenv
from microsre.context.budget import ContextBudget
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
    monkeypatch.setenv("LLM_MAX_RETRIES", "47")


def test_removed_budget_keys_are_ignored(tmp_path: Path) -> None:
    """旧文件中的预算项即使无效也不影响读取，不再出现在 CLI 配置提示中。"""
    (tmp_path / ".env").write_text(
        "LLM_API_KEY=offline-marker\n"
        "LLM_BASE_URL=https://example.invalid/v1\n"
        "LLM_MODEL=test-model\n"
        "AGENT_MAX_STEPS=4\n"
        "AGENT_MAX_TOOL_CALLS=-1\n"
        "AGENT_MAX_TOTAL_TOKENS=invalid\n"
        "AGENT_TIMEOUT_SECONDS=nan\n"
        "TOOL_TIMEOUT_SECONDS=${LLM_TIMEOUT_SECONDS}\n"
        "LLM_MAX_RETRIES=0\n"
        "LLM_TIMEOUT_SECONDS=8\n",
        encoding="utf-8-sig",
    )

    settings = load_config().llm
    assert settings.timeout_seconds == 8
    assert settings.max_retries == 0
    assert parse_agent_config(read_dotenv()).max_steps == 4


@pytest.mark.parametrize(
    "value", ["", "-1", "1.0", "1.5", "true", "private-marker", "${LLM_MAX_RETRIES}"]
)
def test_invalid_retry_count_is_sanitized(tmp_path: Path, value: str) -> None:
    """重试次数只接受非负整数，无效配置仅提示变量名且不影响轮数。"""
    (tmp_path / ".env").write_text(
        "LLM_API_KEY=offline-marker\n"
        "LLM_BASE_URL=https://example.invalid/v1\n"
        "LLM_MODEL=test-model\n"
        f"LLM_MAX_RETRIES={value}\n",
        encoding="utf-8",
    )
    with pytest.raises(LLMConfigurationError, match="LLM_MAX_RETRIES") as caught:
        load_config().llm
    assert "private-marker" not in str(caught.value)
    assert "offline-marker" not in str(caught.value)


def test_max_steps_defaults_without_system_fallback(tmp_path: Path) -> None:
    """文件或字段缺失时均使用默认轮数，忽略系统变量。"""
    assert parse_agent_config(read_dotenv()).max_steps == 10
    (tmp_path / ".env").write_text("LOG_LEVEL=INFO\n", encoding="utf-8")
    assert parse_agent_config(read_dotenv()).max_steps == 10


def test_max_steps_are_independent_of_model_settings(tmp_path: Path) -> None:
    """轮数在解析执行配置时校验。"""
    (tmp_path / ".env").write_text("AGENT_MAX_STEPS=3\n", encoding="utf-8-sig")
    assert parse_agent_config(read_dotenv()).max_steps == 3


def test_integer_options_keep_quoted_whitespace_compatibility(tmp_path: Path) -> None:
    """带引号的旧配置允许整数两侧有空格，拆分加载逻辑后仍应接受。"""
    (tmp_path / ".env").write_text(
        "LLM_API_KEY=offline-marker\n"
        "LLM_BASE_URL=https://example.invalid/v1\n"
        "LLM_MODEL=test-model\n"
        'AGENT_MAX_STEPS=" 4 "\n'
        'LLM_MAX_RETRIES=" 0 "\n',
        encoding="utf-8",
    )
    assert parse_agent_config(read_dotenv()).max_steps == 4
    assert load_config().llm.max_retries == 0


@pytest.mark.parametrize("value", ["", "0", "-1", "2.5", "private-marker", "${AGENT_MAX_STEPS}"])
def test_invalid_dotenv_max_steps_are_rejected(tmp_path: Path, value: str) -> None:
    """不展开变量或回显配置值，启动时拒绝无效轮数。"""
    (tmp_path / ".env").write_text(f"AGENT_MAX_STEPS={value}\n", encoding="utf-8")
    with pytest.raises(LLMConfigurationError, match="AGENT_MAX_STEPS") as caught:
        parse_agent_config(read_dotenv()).max_steps
    assert "private-marker" not in str(caught.value)


def test_only_current_dotenv_supplies_settings(tmp_path: Path) -> None:
    """各项模型配置均从当前目录的 .env 读取，忽略同名系统变量和无关字段。"""
    (tmp_path / ".env").write_text(
        "LLM_API_KEY=file-only-value\n"
        "LLM_BASE_URL=http://localhost:8000/v1\n"
        "LLM_MODEL=file-model\n"
        "LLM_TIMEOUT_SECONDS=4\n"
        "LLM_MAX_RETRIES=5\n"
        "AGENT_MAX_STEPS=6\n"
        "LOG_LEVEL=INFO\n",
        encoding="utf-8",
    )

    settings = load_config().llm

    assert isinstance(settings, LLMSettings)
    assert settings.api_key.get_secret_value() == "file-only-value"
    assert isinstance(settings.base_url, AnyHttpUrl)
    assert str(settings.base_url) == "http://localhost:8000/v1"
    assert settings.model == "file-model"
    assert settings.timeout_seconds == 4
    assert settings.max_retries == 5


def test_dotenv_defaults_and_key_redaction(tmp_path: Path) -> None:
    """文件未设置超时时使用默认值，常见展示方式均隐藏密钥。"""
    marker = "offline-test-marker"
    (tmp_path / ".env").write_text(
        f"LLM_API_KEY={marker}\nLLM_BASE_URL=https://example.invalid/v1\nLLM_MODEL=test-model\n",
        encoding="utf-8",
    )

    settings = load_config().llm

    assert isinstance(settings.api_key, SecretStr)
    assert settings.api_key.get_secret_value() == marker
    assert settings.model == "test-model"
    assert settings.timeout_seconds == 30
    assert settings.max_retries == 2
    config = parse_agent_config(read_dotenv())
    assert config.context_budget == ContextBudget(context_window=131_072)
    assert config.tool_result_compression_threshold_tokens == 2048
    assert config.summary_max_tokens == 1024
    assert config.recent_history_ratio == 0.5
    assert marker not in str(settings)
    assert marker not in repr(settings)
    assert marker not in settings.model_dump_json()


def test_history_compaction_uses_exact_file_keys(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """系统变量和带 LLM 前缀的别名均不能改变历史压缩配置。"""
    monkeypatch.setenv("DEFAULT_SUMMARY_MAX_TOKENS", "7")
    monkeypatch.setenv("DEFAULT_RECENT_HISTORY_RATIO", "0.8")
    path = tmp_path / ".env"
    base = (
        "LLM_API_KEY=offline-marker\nLLM_BASE_URL=https://example.invalid\nLLM_MODEL=test\n"
        "LLM_SUMMARY_MAX_TOKENS=1\nLLM_RECENT_HISTORY_RATIO=0.1\n"
        "LLM_DEFAULT_SUMMARY_MAX_TOKENS=2\nLLM_DEFAULT_RECENT_HISTORY_RATIO=0.2\n"
    )
    path.write_text(base, encoding="utf-8")
    defaults = parse_agent_config(read_dotenv())
    assert defaults.summary_max_tokens == 1024 and defaults.recent_history_ratio == 0.5
    path.write_text(
        base + "LLM_CONTEXT_WINDOW=8192\n"
        "DEFAULT_SUMMARY_MAX_TOKENS=512\nDEFAULT_RECENT_HISTORY_RATIO=0.75\n",
        encoding="utf-8-sig",
    )
    settings = parse_agent_config(read_dotenv())
    assert settings.summary_max_tokens == 512 and settings.recent_history_ratio == 0.75
    assert settings.tool_result_compression_threshold_tokens == 2048


@pytest.mark.parametrize(
    ("key", "value"),
    [
        ("DEFAULT_SUMMARY_MAX_TOKENS", ""),
        ("DEFAULT_SUMMARY_MAX_TOKENS", "0"),
        ("DEFAULT_SUMMARY_MAX_TOKENS", "1.5"),
        ("DEFAULT_SUMMARY_MAX_TOKENS", "-1"),
        ("DEFAULT_SUMMARY_MAX_TOKENS", "true"),
        ("DEFAULT_SUMMARY_MAX_TOKENS", "${LLM_API_KEY}"),
        ("DEFAULT_RECENT_HISTORY_RATIO", ""),
        ("DEFAULT_RECENT_HISTORY_RATIO", "-0.1"),
        ("DEFAULT_RECENT_HISTORY_RATIO", "0"),
        ("DEFAULT_RECENT_HISTORY_RATIO", "1"),
        ("DEFAULT_RECENT_HISTORY_RATIO", "1.2"),
        ("DEFAULT_RECENT_HISTORY_RATIO", "NaN"),
        ("DEFAULT_RECENT_HISTORY_RATIO", "inf"),
        ("DEFAULT_RECENT_HISTORY_RATIO", "-inf"),
        ("DEFAULT_RECENT_HISTORY_RATIO", "private-marker"),
    ],
)
def test_invalid_history_options_are_sanitized(tmp_path: Path, key: str, value: str) -> None:
    """检查显式填写的参数，错误仅提示准确的配置名称。"""
    (tmp_path / ".env").write_text(
        "LLM_API_KEY=offline-marker\nLLM_BASE_URL=https://example.invalid\nLLM_MODEL=test\n"
        f"LLM_CONTEXT_WINDOW=8192\n{key}={value}\n",
        encoding="utf-8",
    )
    with pytest.raises(LLMConfigurationError, match=key) as error:
        parse_agent_config(read_dotenv())
    assert "marker" not in str(error.value) and "LLM_API_KEY" not in str(error.value)


def test_compression_threshold_uses_only_file_without_requiring_budget(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """仅从当前目录读取正整数阈值，独立于上下文窗口和系统环境。"""
    key = "LLM_TOOL_RESULT_COMPRESSION_THRESHOLD_TOKENS"
    monkeypatch.setenv(key, "99")
    path = tmp_path / ".env"
    base = "LLM_API_KEY=offline-marker\nLLM_BASE_URL=https://example.invalid\nLLM_MODEL=test\n"
    path.write_text(base, encoding="utf-8")
    assert parse_agent_config(read_dotenv()).tool_result_compression_threshold_tokens == 2048
    path.write_text(base + f'{key}=" 512 "\n', encoding="utf-8-sig")
    settings = parse_agent_config(read_dotenv())
    assert settings.tool_result_compression_threshold_tokens == 512
    assert settings.context_budget == ContextBudget(context_window=131_072)


@pytest.mark.parametrize(
    "suffix", ["", "=", "=0", "=-1", "=1.0", "=true", "=private-marker", "=${LLM_API_KEY}"]
)
def test_invalid_compression_threshold_is_sanitized(tmp_path: Path, suffix: str) -> None:
    """显式空值、无效数字或插值只提示键名，不泄露填写内容。"""
    key = "LLM_TOOL_RESULT_COMPRESSION_THRESHOLD_TOKENS"
    (tmp_path / ".env").write_text(
        "LLM_API_KEY=offline-marker\nLLM_BASE_URL=https://example.invalid\nLLM_MODEL=test\n"
        f"{key}{suffix}\n",
        encoding="utf-8",
    )
    with pytest.raises(LLMConfigurationError, match=key) as error:
        parse_agent_config(read_dotenv())
    assert "marker" not in str(error.value) and "LLM_API_KEY" not in str(error.value)


def test_example_budget_reserves_space_from_128k(tmp_path: Path) -> None:
    """校验示例窗口及两项预留组合，防止文档与实际解析结果偏离。"""
    example = Path(__file__).resolve().parents[1] / ".env.example"
    content = example.read_text(encoding="utf-8")
    for name, value in [
        ("LLM_API_KEY", "offline-marker"),
        ("LLM_BASE_URL", "https://example.invalid"),
        ("LLM_MODEL", "test"),
    ]:
        content = content.replace(f"{name}=\n", f"{name}={value}\n")
    (tmp_path / ".env").write_text(content, encoding="utf-8")
    budget = parse_agent_config(read_dotenv()).context_budget
    assert budget.context_window == 131_072
    assert budget.input_budget_tokens == 118_784


def test_context_budget_uses_only_explicit_file_settings(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """同名系统变量不能改变预算或补齐预留项，不根据模型名推断窗口。"""
    monkeypatch.setenv("LLM_CONTEXT_WINDOW", "400")
    monkeypatch.setenv("LLM_RESERVED_OUTPUT_TOKENS", "3")
    monkeypatch.setenv("LLM_CONTEXT_SAFETY_MARGIN", "7")
    path = tmp_path / ".env"
    base = (
        "LLM_API_KEY=offline-marker\nLLM_BASE_URL=https://example.invalid/v1\n"
        "LLM_MODEL=test-64k\nLLM_CONTEXT_BUDGET=invalid\n"
    )
    path.write_text(base, encoding="utf-8")
    assert parse_agent_config(read_dotenv()).context_budget == ContextBudget(context_window=131_072)
    window = base + 'LLM_CONTEXT_WINDOW=" 65536 "\n'
    path.write_text(window, encoding="utf-8-sig")
    assert parse_agent_config(read_dotenv()).context_budget == ContextBudget(context_window=65536)
    path.write_text(
        window + "LLM_RESERVED_OUTPUT_TOKENS=8192\nLLM_CONTEXT_SAFETY_MARGIN=4096\n",
        encoding="utf-8",
    )
    assert parse_agent_config(read_dotenv()).context_budget == ContextBudget(
        context_window=65536, reserved_output_tokens=8192, safety_margin=4096
    )


@pytest.mark.parametrize(
    ("options", "affected"),
    [
        ("CONTEXT_WINDOW", ["CONTEXT_WINDOW"]),
        ("CONTEXT_WINDOW=", ["CONTEXT_WINDOW"]),
        ("CONTEXT_WINDOW=0", ["CONTEXT_WINDOW"]),
        ("CONTEXT_WINDOW=-1", ["CONTEXT_WINDOW"]),
        ("CONTEXT_WINDOW=1.0", ["CONTEXT_WINDOW"]),
        ("CONTEXT_WINDOW=true", ["CONTEXT_WINDOW"]),
        ("CONTEXT_WINDOW=${LLM_MAX_RETRIES}", ["CONTEXT_WINDOW"]),
        ("RESERVED_OUTPUT_TOKENS=0", ["CONTEXT_WINDOW", "RESERVED_OUTPUT_TOKENS"]),
        ("CONTEXT_SAFETY_MARGIN=1", ["CONTEXT_WINDOW", "CONTEXT_SAFETY_MARGIN"]),
        ("CONTEXT_WINDOW=8\nRESERVED_OUTPUT_TOKENS=-1", ["RESERVED_OUTPUT_TOKENS"]),
        ("CONTEXT_WINDOW=8\nCONTEXT_SAFETY_MARGIN=0.0", ["CONTEXT_SAFETY_MARGIN"]),
        ("CONTEXT_WINDOW=8\nCONTEXT_SAFETY_MARGIN=private-marker", ["CONTEXT_SAFETY_MARGIN"]),
        (
            "CONTEXT_WINDOW=8\nRESERVED_OUTPUT_TOKENS=8",
            ["CONTEXT_WINDOW", "RESERVED_OUTPUT_TOKENS"],
        ),
        (
            "CONTEXT_WINDOW=8\nRESERVED_OUTPUT_TOKENS=6\nCONTEXT_SAFETY_MARGIN=3",
            ["CONTEXT_WINDOW", "RESERVED_OUTPUT_TOKENS", "CONTEXT_SAFETY_MARGIN"],
        ),
    ],
)
def test_invalid_budget_reports_only_related_keys(
    tmp_path: Path, options: str, affected: list[str]
) -> None:
    """缺失窗口、非法单项与跨字段冲突都只展示相关键名。"""
    lines = "".join(f"LLM_{item}\n" for item in options.splitlines())
    (tmp_path / ".env").write_text(
        "LLM_API_KEY=offline-marker\nLLM_BASE_URL=https://example.invalid\n"
        "LLM_MODEL=private-model\nLLM_MAX_RETRIES=2\n" + lines,
        encoding="utf-8",
    )
    with pytest.raises(LLMConfigurationError) as error:
        parse_agent_config(read_dotenv())
    assert str(error.value) == "请检查模型配置：" + "、".join("LLM_" + name for name in affected)


def test_missing_dotenv_rejects_system_settings() -> None:
    """即使所有系统变量均有效，缺少 .env 也必须报告配置错误。"""
    with pytest.raises(LLMConfigurationError):
        load_config().llm


def test_dotenv_cannot_expand_a_system_secret(tmp_path: Path) -> None:
    """禁止通过文件中的变量占位符间接读取系统凭据。"""
    (tmp_path / ".env").write_text(
        "LLM_API_KEY=${LLM_API_KEY}\nLLM_BASE_URL=https://example.invalid/v1\nLLM_MODEL=test\n",
        encoding="utf-8",
    )
    with pytest.raises(LLMConfigurationError, match="LLM_API_KEY"):
        load_config().llm


def test_invalid_dotenv_encoding_is_sanitized(tmp_path: Path) -> None:
    """读取失败时不应在异常中回显文件内容。"""
    (tmp_path / ".env").write_bytes(b"LLM_API_KEY=offline-marker\xff")
    with pytest.raises(LLMConfigurationError) as caught:
        load_config().llm
    assert "offline-marker" not in str(caught.value)
    with pytest.raises(LLMConfigurationError, match=".env") as caught:
        parse_agent_config(read_dotenv())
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
        load_config().llm

    assert "offline-marker" not in str(error.value)
    assert "offline-marker" not in repr(error.value)
