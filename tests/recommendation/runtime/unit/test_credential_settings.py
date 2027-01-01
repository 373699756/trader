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


def test_protected_assignments_are_selected_by_provider(tmp_path, monkeypatch) -> None:
    raw = RuntimeDocument()
    raw["gpt"]["enabled"] = True
    path = WriteRuntimeConfig(tmp_path, raw)
    shared = tmp_path / ".token_key"
    shared.write_text("OPENAI_API_KEY=openai-file\nTUSHARE_TOKEN=market-file\n", encoding="utf-8")
    shared.chmod(0o600)
    for name in ("OPENAI_API_KEY", "TUSHARE_TOKEN", "TUSHARE_TOKEN_FILE"):
        monkeypatch.delenv(name, raising=False)

    loaded = LoadRuntimeSettings(path)
    assert loaded.gpt.api_key == "openai-file"
    assert loaded.market_data.tushare.token == "market-file"
    assert "openai-file" not in repr(loaded)
    monkeypatch.setenv("OPENAI_API_KEY", "openai-env")
    assert LoadRuntimeSettings(path).gpt.api_key == "openai-env"
    offline = LoadRuntimeSettings(path, offline=True)
    assert offline.gpt.credential_error == "offline"
    assert offline.gpt.api_key == ""


@pytest.mark.parametrize("line", ["OPENAI_API_KEY=", "OPENAI_API_KEY=a\nOPENAI_API_KEY=b", "OPENAI_API_KEY=bad key"])
def test_invalid_gpt_credential_isolated_from_market(tmp_path, monkeypatch, line) -> None:
    raw = RuntimeDocument()
    raw["gpt"]["enabled"] = True
    path = WriteRuntimeConfig(tmp_path, raw)
    shared = tmp_path / ".token_key"
    shared.write_text(f"{line}\nTUSHARE_TOKEN=market-file\n", encoding="utf-8")
    shared.chmod(0o600)
    for name in ("OPENAI_API_KEY", "TUSHARE_TOKEN", "TUSHARE_TOKEN_FILE"):
        monkeypatch.delenv(name, raising=False)
    loaded = LoadRuntimeSettings(path)
    assert loaded.gpt.api_key == ""
    assert loaded.gpt.credential_error == "credential_invalid"
    assert loaded.market_data.tushare.token == "market-file"


@pytest.mark.parametrize("line,expected", [("OPENAI_API_KEY=openai-file", "openai-file"), ("ambiguous", "")])
def test_shared_file_never_reuses_gpt_key_for_market(tmp_path, monkeypatch, line, expected) -> None:
    raw = RuntimeDocument()
    raw["gpt"]["enabled"] = True
    path = WriteRuntimeConfig(tmp_path, raw)
    shared = tmp_path / ".token_key"
    shared.write_text(line, encoding="utf-8")
    shared.chmod(0o600)
    for name in ("OPENAI_API_KEY", "TUSHARE_TOKEN", "TUSHARE_TOKEN_FILE"):
        monkeypatch.delenv(name, raising=False)
    loaded = LoadRuntimeSettings(path)
    assert loaded.gpt.api_key == expected
    assert loaded.market_data.tushare.token == ""


def test_disabled_gpt_and_retired_deepseek_do_not_read_credentials(tmp_path, monkeypatch) -> None:
    raw = RuntimeDocument()
    raw["gpt"]["enabled"] = False
    raw["deepseek"]["enabled"] = True
    path = WriteRuntimeConfig(tmp_path, raw)
    monkeypatch.setenv("TUSHARE_TOKEN", "fixture-token")
    environment_get = os.environ.get

    def guarded_environment_get(name, default=None):
        if name in {"OPENAI_API_KEY", "DEEPSEEK_API_KEY", "DEEPSEEK_API_KEY_FILE"}:
            pytest.fail("disabled provider consulted credential environment")
        return environment_get(name, default)

    monkeypatch.setattr(os.environ, "get", guarded_environment_get)
    monkeypatch.setattr(runtime_loader, "ReadCredentialFile", lambda *_args, **_options: pytest.fail("read key file"))
    with pytest.warns(RuntimeWarning, match="DeepSeek is disabled"):
        loaded = LoadRuntimeSettings(path)
    assert not loaded.deepseek.enabled and loaded.deepseek.api_key == ""
    assert not loaded.gpt.enabled and loaded.gpt.credential_error == "disabled"


@pytest.mark.parametrize("provider", ["gpt", "deepseek"])
def test_provider_flags_are_boolean(tmp_path, monkeypatch, provider) -> None:
    raw = RuntimeDocument()
    raw[provider]["enabled"] = "false"
    monkeypatch.setenv("TUSHARE_TOKEN", "fixture-token")
    with pytest.raises(ConfigurationError, match="enabled must be a boolean"):
        LoadRuntimeSettings(WriteRuntimeConfig(tmp_path, raw))


@pytest.mark.skipif(os.name != "posix", reason="POSIX permission contract")
def test_gpt_rejects_insecure_shared_file_without_exposing_key(tmp_path, monkeypatch) -> None:
    raw = RuntimeDocument()
    raw["gpt"]["enabled"] = True
    key_file = tmp_path / ".token_key"
    key_file.write_text("OPENAI_API_KEY=fixture-key\n", encoding="utf-8")
    key_file.chmod(0o644)
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    monkeypatch.delenv("TUSHARE_TOKEN", raising=False)
    monkeypatch.delenv("TUSHARE_TOKEN_FILE", raising=False)
    with pytest.warns(RuntimeWarning, match="shared credential file invalid"):
        loaded = LoadRuntimeSettings(WriteRuntimeConfig(tmp_path, raw))
    assert loaded.market_data.tushare.token == ""
    assert loaded.gpt.credential_error == "credential_invalid" and loaded.gpt.api_key == ""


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
