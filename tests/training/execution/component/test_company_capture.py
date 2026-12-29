"""Candidate adoption must come from a completed independent preload at the real business time."""

from __future__ import annotations

import hashlib
import json
import shutil
from collections.abc import Callable
from dataclasses import replace
from datetime import datetime, timedelta
from importlib.util import find_spec
from pathlib import Path

import pytest

from tests.helpers.shared.configuration import RuntimeSettingsFixture, SQLitePolicyFixture
from tests.helpers.training.company_replay import (
    REPLAY_CLOSE,
    REPLAY_CODES,
    REPLAY_DATES,
    REPLAY_LISTED,
    CompanyReplayPublications,
    CompanyReplayReferences,
)
from tests.helpers.training.company_replay_models import PublishReplayModels
from trader import bootstrap
from trader.download.infra.reference_index import SQLiteReferenceIndex
from trader.entrypoints.cli import Main
from trader.infra.settings.data_paths import DataPaths
from trader.recommendation.application.ports.scoring import TomorrowNativeInput
from trader.recommendation.domain.market.models import Board, FeatureSnapshot
from trader.recommendation.domain.scoring.profile_identity import SCORING_PROFILE_IDS
from trader.recommendation.infra.settings.loading import LoadStrategySettings
from trader.training.infra.research.company_replay_reference import VerifyReplayReference


def _publish_issuer_names(path: Path) -> str:
    index = SQLiteReferenceIndex(path, sqlite_policy=SQLitePolicyFixture())
    current = index.read()
    assert current is not None
    securities = tuple(
        replace(item, name={"600001": "AＳＴ样本", "600002": "样本退"}.get(item.code, item.name))
        for item in current.official_universe
    )
    evidence = tuple(
        replace(item, status="ever_st" if item.code == "600003" else "unknown") for item in current.st_evidence
    )
    updated = replace(current, official_universe=securities, st_evidence=evidence)
    index.publish(updated, evidence, completion_clock=lambda: REPLAY_CLOSE - timedelta(hours=5))
    return updated.identity


def test_replay_checks_official_name_independently_of_ordinary_quote(
    tmp_path: Path, application_feature_factory: Callable[[str, datetime], FeatureSnapshot],
) -> None:
    _, industry = CompanyReplayReferences(tmp_path)
    identity = _publish_issuer_names(tmp_path / "reference.sqlite3")

    def verify(code: str) -> None:
        feature = application_feature_factory(code, REPLAY_CLOSE)
        quote = replace(
            feature.quote,
            industry=industry.display_name,
            board=Board.MAIN,
            exchange="SSE",
            listing_date=REPLAY_LISTED,
        )
        market = (replace(feature, quote=quote, model_industry=industry),)
        native = TomorrowNativeInput(
            REPLAY_CLOSE.date(), "final_review", "market:1", "fixture", REPLAY_CLOSE, market, (), (), 30.0, 30.0,
        )
        assert VerifyReplayReference(
            tmp_path, native, REPLAY_CLOSE, identity, sqlite_policy=SQLitePolicyFixture(), cancel_requested=lambda: False,
        ) == REPLAY_DATES

    verify("600004")
    for code in ("600001", "600002", "600003"):
        with pytest.raises(ValueError, match="company_replay_reference_population_mismatch"):
            verify(code)


def _prepare(tmp_path: Path, *, stale_candidate: bool = False) -> tuple[list[str], DataPaths, Path, str, str]:
    project = tmp_path / "project"
    runtime = RuntimeSettingsFixture()
    config = shutil.copytree(runtime.config_path.parent, project / "config")
    (config / "private.json").write_bytes(b"{}")
    paths = DataPaths(project / "data")
    paths.reference.mkdir(parents=True)
    CompanyReplayReferences(paths.reference)
    (paths.reference / "reference.sqlite3").rename(paths.reference_database)
    strategy = LoadStrategySettings(runtime.strategy_config_path, scoring_profile="v1")
    if stale_candidate:
        _, current, publication = CompanyReplayPublications(
            tmp_path, strategy, current_published_at=REPLAY_CLOSE - timedelta(hours=3),
        )
    else:
        _, current, publication = CompanyReplayPublications(tmp_path, strategy)
    shutil.copytree(tmp_path / "current", paths.company.parent)
    PublishReplayModels(paths.models, runtime.project_root)

    candidate = tmp_path / "candidate" / paths.company.name
    output = tmp_path / "output"
    day = output / "inputs" / REPLAY_CLOSE.date().isoformat()
    args = [
        "--config", str(config / "runtime.json"), "research-company-replay",
        "--capture-candidate", str(candidate), "--evidence-dir", str(output),
    ]
    return args, paths, day, current.publication, publication


def test_capture_rejects_unreplayable_inputs_before_publishing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    args, _, day, _, _ = _prepare(tmp_path, stale_candidate=True)
    monkeypatch.setattr(bootstrap, "_utc_now", lambda: REPLAY_CLOSE - timedelta(hours=1))
    config = Path(args[1])
    alternate = config.with_name("other.json")
    shutil.copyfile(config, alternate)
    assert Main(["--config", str(alternate), *args[2:]]) == 2
    assert json.loads(capsys.readouterr().out)["error_code"] == "candidate_capture_configuration_mismatch"
    assert not day.exists()
    assert Main(args) == 2
    assert json.loads(capsys.readouterr().out)["error_code"] == "candidate_capture_publication_mismatch"
    assert not day.exists()
    external = tmp_path / "external.json"
    shutil.copyfile(config.with_name("strategy.json"), external)
    settings = json.loads(config.read_text())
    settings["strategy_config"] = str(external)
    config.write_text(json.dumps(settings))
    assert Main(args) == 2
    assert json.loads(capsys.readouterr().out)["error_code"] == "candidate_capture_configuration_mismatch"
    assert not day.exists()


def test_capture_preloads_independent_candidate_and_keeps_original_receipts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    args, paths, day, current, publication = _prepare(tmp_path)
    reference = _publish_issuer_names(paths.reference_database)
    candidate = tmp_path / "candidate" / paths.company.name
    now = REPLAY_CLOSE - timedelta(hours=1)
    monkeypatch.setattr(bootstrap, "_utc_now", lambda: now)
    assert Main([*args, "--audit-dates", now.date().isoformat()]) == 2
    capsys.readouterr()
    assert Main([*args, "--verify-fallback", "a" * 64]) == 2
    capsys.readouterr()
    for options in (
        ["--verify-fallback", "a" * 64],
        ["--audit-dates", "2026-10-08", "2026-10-09", "--verify-fallback", "a" * 64],
        ["--audit-dates", "2026-10-08", "--verify-fallback", "invalid"],
    ):
        assert Main([*args[:3], *args[-2:], *options]) == 2
        capsys.readouterr()
    wal = Path(f"{candidate}-wal")
    wal.write_bytes(b"pending")
    assert Main(args) == 2
    assert json.loads(capsys.readouterr().out)["error_code"] == "candidate_capture_pending_transaction"
    assert not day.exists()
    wal.write_bytes(b"")
    model = paths.models / "v5/d25/model.json"
    original = model.read_bytes()
    model.write_bytes((paths.models / "v3/d25/model.json").read_bytes())
    assert Main(args) == 2
    assert json.loads(capsys.readouterr().out)["error_code"] == "candidate_capture_model_mismatch"
    assert not day.exists()
    model.write_bytes(original)
    if find_spec("torch") is None:
        assert Main(args) == 2
        assert json.loads(capsys.readouterr().out)["error_code"] == "candidate_capture_model_mismatch"
        assert not day.exists()
        return
    assert Main(args) == 0
    summary = json.loads(capsys.readouterr().out)
    assert summary["status"] == "candidate_inputs_captured" and summary["population_count"] == len(REPLAY_CODES) - 3
    assert summary["reference_identity"] == reference
    assert summary["current_company_identity"] == current != publication == summary["publication"]
    assert summary["runtime_adoption_verified"] is False
    models = summary["decoded_models"]
    assert len(models) == 8
    assert {(item["profile_id"], item["strategy"]) for item in models} == {
        (profile, strategy) for profile in SCORING_PROFILE_IDS for strategy in ("tomorrow", "d25")
    }
    for item in models:
        metadata = json.loads((paths.models / item["profile_id"] / item["strategy"] / "metadata.json").read_bytes())
        if item["strategy"] == "tomorrow":
            assert item["model_hash"] == item["publication_hash"] == item["training_run_hash"] == metadata["identity"]
            assert item["label_cutoff"] == metadata["calibration_dates"][-1]
            assert item["training_history_hash"] == metadata["history_snapshot_hash"]
        else:
            assert item["model_hash"] == metadata["model_hash"]
            assert item["publication_hash"] == metadata["metadata_hash"]
            assert item["label_cutoff"] == metadata["label_cutoff"]
            assert item["training_history_hash"] == metadata["input_hash"]
            assert item["training_run_hash"] == metadata["training_run_hash"]
    assert summary["calendar_through"] == REPLAY_DATES[-1].isoformat() and not summary["missing_prediction_windows"]
    assert summary["prediction_dates"] == {
        "tomorrow": [REPLAY_DATES[62].isoformat()], "d25": [day.isoformat() for day in REPLAY_DATES[63:]],
    }
    assert not summary["production_authority"] and not summary["terminal_holdout_opened"]
    receipt = (day / "candidate" / "adoption.json").read_bytes()
    assert hashlib.sha256(receipt).hexdigest() == summary["candidate_adoption_sha256"]
    assert json.loads(receipt) == {
        "adopted_at": now.isoformat(), "observed_at": now.isoformat(), "publication": summary["publication"],
    }
    assert not (day / "config" / "private.json").exists()
    assert (day / "models/v5/d25/model.json").read_bytes() == original
    for source, target in ((paths.company, day / "current"), (candidate, day / "candidate")):
        assert not (target / source.name).samefile(source)
        for path in (source, Path(f"{source}.sha256")):
            assert (target / path.name).read_bytes() == path.read_bytes()
    assert Main(args) == 2
    assert json.loads(capsys.readouterr().out)["error_code"] == "candidate_capture_paths_invalid"
    assert (day / "candidate" / "adoption.json").read_bytes() == receipt
    now = REPLAY_CLOSE
    assert Main([*args[:-1], str(tmp_path / "late")]) == 2
    assert json.loads(capsys.readouterr().out)["error_code"] == "candidate_capture_outside_window"
    assert not (tmp_path / "late").exists()
