from __future__ import annotations

import os

import pytest

import trader.infra.settings.runtime_loader as runtime_loader
from tests.helpers.recommendation.config_documents import RUNTIME_CONFIG, RuntimeDocument, WriteRuntimeConfig
from trader.infra.settings import ConfigurationError, LoadRuntimeSettings


@pytest.mark.parametrize("model", ["deepseek-chat", "deepseek-reasoner", "unknown-model"])
def test_runtime_settings_rejects_unapproved_primary_model(tmp_path, model: str) -> None:
    raw = RuntimeDocument()
    raw["deepseek"]["model"] = model
    changed_path = WriteRuntimeConfig(tmp_path, raw)

    with pytest.raises(ConfigurationError, match="primary model"):
        LoadRuntimeSettings(changed_path)


def test_runtime_settings_loads_deepseek_key_from_protected_file(tmp_path, monkeypatch) -> None:
    key_file = tmp_path / "deepseek.key"
    key_file.write_text("DEEPSEEK_API_KEY=secret-from-file\n", encoding="utf-8")
    key_file.chmod(0o600)
    monkeypatch.delenv("DEEPSEEK_API_KEY", raising=False)
    monkeypatch.setenv("DEEPSEEK_API_KEY_FILE", str(key_file))

    raw = RuntimeDocument()
    raw["deepseek"]["enabled"] = True
    runtime = LoadRuntimeSettings(WriteRuntimeConfig(tmp_path, raw))

    assert runtime.deepseek.api_key == "secret-from-file"


def test_runtime_settings_loads_both_credentials_from_one_protected_assignment_file(tmp_path, monkeypatch) -> None:
    credential_file = tmp_path / ".token_key"
    credential_file.write_text(
        "DEEPSEEK_API_KEY=deepseek-from-file\nTUSHARE_TOKEN=tushare-from-file\n",
        encoding="utf-8",
    )
    credential_file.chmod(0o600)
    monkeypatch.delenv("DEEPSEEK_API_KEY", raising=False)
    monkeypatch.delenv("TUSHARE_TOKEN", raising=False)
    monkeypatch.setenv("DEEPSEEK_API_KEY_FILE", str(credential_file))
    monkeypatch.setenv("TUSHARE_TOKEN_FILE", str(credential_file))

    raw = RuntimeDocument()
    raw["deepseek"]["enabled"] = True
    runtime = LoadRuntimeSettings(WriteRuntimeConfig(tmp_path, raw))

    assert runtime.deepseek.api_key == "deepseek-from-file"
    assert runtime.market_data.tushare.token == "tushare-from-file"


def test_runtime_settings_prefers_deepseek_environment_key(tmp_path, monkeypatch) -> None:
    missing_file = tmp_path / "missing.key"
    monkeypatch.setenv("DEEPSEEK_API_KEY", "secret-from-environment")
    monkeypatch.setenv("DEEPSEEK_API_KEY_FILE", str(missing_file))

    raw = RuntimeDocument()
    raw["deepseek"]["enabled"] = True
    runtime = LoadRuntimeSettings(WriteRuntimeConfig(tmp_path, raw))

    assert runtime.deepseek.api_key == "secret-from-environment"


@pytest.mark.parametrize("enabled", (False, True))
@pytest.mark.parametrize(
    ("failure", "message"),
    (
        ("missing", "DEEPSEEK_API_KEY_FILE does not exist"),
        ("insecure", "must not be accessible by group or other users"),
        ("malformed", "unsupported assignment"),
    ),
)
def test_deepseek_key_file_errors_apply_only_when_enabled(tmp_path, monkeypatch, enabled, failure, message) -> None:
    if failure == "insecure" and os.name != "posix":
        pytest.skip("POSIX permission contract")
    key_file = tmp_path / "deepseek.key"
    if failure != "missing":
        key_file.write_text("UNKNOWN=value\n" if failure == "malformed" else "fixture-key\n", encoding="utf-8")
        key_file.chmod(0o644 if failure == "insecure" else 0o600)
    monkeypatch.delenv("DEEPSEEK_API_KEY", raising=False)
    monkeypatch.setenv("DEEPSEEK_API_KEY_FILE", str(key_file))
    monkeypatch.setenv("TUSHARE_TOKEN", "fixture-token")
    raw = RuntimeDocument()
    raw["deepseek"]["enabled"] = enabled
    config_path = WriteRuntimeConfig(tmp_path, raw)

    if enabled:
        with pytest.raises(ConfigurationError, match=message):
            LoadRuntimeSettings(config_path)
    else:
        runtime = LoadRuntimeSettings(config_path)
        assert not runtime.deepseek.enabled
        assert runtime.deepseek.api_key == ""


def test_disabled_deepseek_does_not_consult_credential_environment_or_loader(tmp_path, monkeypatch) -> None:
    raw = RuntimeDocument()
    raw["deepseek"]["enabled"] = False
    config_path = WriteRuntimeConfig(tmp_path, raw)
    monkeypatch.setenv("TUSHARE_TOKEN", "fixture-token")
    environment_get = os.environ.get

    def guarded_environment_get(name, default=None):
        if name in {"DEEPSEEK_API_KEY", "DEEPSEEK_API_KEY_FILE"}:
            pytest.fail("disabled DeepSeek consulted credential environment")
        return environment_get(name, default)

    monkeypatch.setattr(os.environ, "get", guarded_environment_get)
    monkeypatch.setattr(
        runtime_loader,
        "_load_deepseek_api_key",
        lambda *args: pytest.fail("disabled DeepSeek invoked credential file loading"),
    )
    runtime = LoadRuntimeSettings(config_path)
    assert runtime.deepseek.api_key == ""


def test_deepseek_toggle_changes_configuration_identity_and_takes_effect_on_reload(tmp_path, monkeypatch) -> None:
    raw = RuntimeDocument()
    raw["deepseek"]["enabled"] = False
    config_path = WriteRuntimeConfig(tmp_path, raw)
    monkeypatch.setenv("DEEPSEEK_API_KEY", "fixture-key")
    monkeypatch.setenv("TUSHARE_TOKEN", "fixture-token")
    disabled = LoadRuntimeSettings(config_path)
    assert disabled.deepseek.api_key == ""
    raw["deepseek"]["enabled"] = True
    WriteRuntimeConfig(tmp_path, raw)

    enabled = LoadRuntimeSettings(config_path)
    assert enabled.config_version != disabled.config_version
    assert enabled.deepseek.enabled and enabled.deepseek.api_key == "fixture-key"
    assert not disabled.deepseek.enabled and disabled.deepseek.api_key == ""


def test_deepseek_enabled_requires_boolean_even_when_credentials_are_unavailable(tmp_path, monkeypatch) -> None:
    raw = RuntimeDocument()
    raw["deepseek"]["enabled"] = "false"
    config_path = WriteRuntimeConfig(tmp_path, raw)
    monkeypatch.setenv("DEEPSEEK_API_KEY_FILE", str(tmp_path / "missing.key"))
    monkeypatch.setenv("TUSHARE_TOKEN", "fixture-token")
    with pytest.raises(ConfigurationError, match="enabled must be a boolean"):
        LoadRuntimeSettings(config_path)


@pytest.mark.skipif(os.name != "posix", reason="POSIX permission contract")
def test_runtime_settings_rejects_insecure_deepseek_key_file(tmp_path, monkeypatch) -> None:
    key_file = tmp_path / "deepseek.key"
    key_file.write_text("secret-from-file\n", encoding="utf-8")
    key_file.chmod(0o644)
    monkeypatch.delenv("DEEPSEEK_API_KEY", raising=False)
    monkeypatch.setenv("DEEPSEEK_API_KEY_FILE", str(key_file))

    raw = RuntimeDocument()
    raw["deepseek"]["enabled"] = True
    config_path = WriteRuntimeConfig(tmp_path, raw)
    with pytest.raises(ConfigurationError, match="must not be accessible by group or other users"):
        LoadRuntimeSettings(config_path)


def test_runtime_settings_loads_tushare_token_with_environment_priority(tmp_path, monkeypatch) -> None:
    token_file = tmp_path / "tushare.token"
    token_file.write_text("file-token\n", encoding="utf-8")
    token_file.chmod(0o600)
    monkeypatch.setenv("TUSHARE_TOKEN", "environment-token")
    monkeypatch.setenv("TUSHARE_TOKEN_FILE", str(token_file))

    runtime = LoadRuntimeSettings(RUNTIME_CONFIG)

    assert runtime.market_data.tushare.token == "environment-token"


def test_runtime_settings_loads_tushare_token_from_configured_protected_file(tmp_path, monkeypatch) -> None:
    raw = RuntimeDocument()
    token_file = tmp_path / "tushare.token"
    token_file.write_text("configured-file-token\n", encoding="utf-8")
    token_file.chmod(0o600)
    raw["market_data"]["tushare"]["token_file"] = str(token_file)
    changed_path = WriteRuntimeConfig(tmp_path, raw)
    monkeypatch.delenv("TUSHARE_TOKEN", raising=False)
    monkeypatch.delenv("TUSHARE_TOKEN_FILE", raising=False)

    runtime = LoadRuntimeSettings(changed_path)

    assert runtime.market_data.tushare.token == "configured-file-token"
    assert runtime.market_data.tushare.token_file == token_file


@pytest.mark.skipif(os.name != "posix", reason="POSIX permission contract")
def test_runtime_settings_rejects_insecure_tushare_token_file(tmp_path, monkeypatch) -> None:
    token_file = tmp_path / "tushare.token"
    token_file.write_text("file-token\n", encoding="utf-8")
    token_file.chmod(0o644)
    monkeypatch.delenv("TUSHARE_TOKEN", raising=False)
    monkeypatch.setenv("TUSHARE_TOKEN_FILE", str(token_file))

    with pytest.raises(ConfigurationError, match="Tushare token file must not be accessible"):
        LoadRuntimeSettings(RUNTIME_CONFIG)
