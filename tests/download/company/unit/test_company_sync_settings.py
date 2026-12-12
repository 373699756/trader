from __future__ import annotations

import json

import pytest

from tests.helpers.shared.configuration import PROJECT_ROOT
from trader.download.infra.download_settings import LoadCompanySyncConfiguration
from trader.infra.settings import ConfigurationError


def test_company_sync_request_and_document_limits(tmp_path) -> None:
    settings = LoadCompanySyncConfiguration(PROJECT_ROOT)
    assert settings.source_timeout_seconds == 8.0
    assert settings.document_download_timeout_seconds == 120.0
    assert settings.document_limits.max_bytes == 16 * 1024 * 1024
    assert settings.document_limits.max_pages == 200
    assert settings.document_failure_retry_seconds == 86400
    assert settings.document_transient_retry_seconds == 900
    assert settings.round_request_limit is None
    assert settings.round_step_limit is None
    assert settings.round_timeout_seconds is None

    config_dir = tmp_path / "config"
    config_dir.mkdir()
    document = json.loads((PROJECT_ROOT / "config/download.json").read_text(encoding="utf-8"))
    document["company"]["source_timeout_seconds"] = 8.01
    (config_dir / "download.json").write_text(json.dumps(document), encoding="utf-8")
    with pytest.raises(ConfigurationError, match="source_timeout_seconds must be at most 8.0"):
        LoadCompanySyncConfiguration(tmp_path)

    document["company"]["source_timeout_seconds"] = 8.0
    document["company"]["document_download_timeout_seconds"] = 120.01
    (config_dir / "download.json").write_text(json.dumps(document), encoding="utf-8")
    with pytest.raises(ConfigurationError, match="document_download_timeout_seconds must be at most 120.0"):
        LoadCompanySyncConfiguration(tmp_path)

    document["company"]["document_download_timeout_seconds"] = 120.0
    document["company"]["document_limits"]["max_bytes"] = 64 * 1024 * 1024 + 1
    (config_dir / "download.json").write_text(json.dumps(document), encoding="utf-8")
    with pytest.raises(ConfigurationError, match="max_bytes must be at most"):
        LoadCompanySyncConfiguration(tmp_path)


@pytest.mark.parametrize("key,value", (("round_request_limit", True), ("round_timeout_seconds", 0)))
def test_company_round_budget_rejects_boolean_requests_and_zero_duration(tmp_path, key, value):
    directory = tmp_path / "config"
    directory.mkdir()
    document = json.loads((PROJECT_ROOT / "config/download.json").read_text(encoding="utf-8"))
    document["company"][key] = value
    (directory / "download.json").write_text(json.dumps(document), encoding="utf-8")
    with pytest.raises(ConfigurationError, match=key):
        LoadCompanySyncConfiguration(tmp_path)


@pytest.mark.parametrize(
    "removed",
    [
        "budget_seconds",
        "structured_component_seconds",
        "announcements_deadline_fraction",
        "documents_deadline_fraction",
    ],
)
def test_removed_company_task_budgets_are_rejected(tmp_path, removed) -> None:
    config_dir = tmp_path / "config"
    config_dir.mkdir()
    document = json.loads((PROJECT_ROOT / "config/download.json").read_text(encoding="utf-8"))
    document["company"][removed] = 1
    (config_dir / "download.json").write_text(json.dumps(document), encoding="utf-8")
    with pytest.raises(ConfigurationError, match="download.company"):
        LoadCompanySyncConfiguration(tmp_path)
