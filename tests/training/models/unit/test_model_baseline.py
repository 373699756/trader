"""Baseline diagnostics must isolate bad pairs and separate loading from acceptance."""

import json
import sys
from datetime import date, datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from scripts.training.models import model_baseline
from trader.recommendation.domain.outcomes.prediction_target import PredictionTarget
from trader.recommendation.domain.publication.models import Strategy
from trader.training.application.resources import TrainingProfileThreads
from trader.training.domain.model_publication import ModelPublicationIdentity
from trader.training.domain.model_quality import ModelQuality
from trader.training.domain.probability_calibration import ProbabilityCalibration


def test_baseline_reports_every_bad_pair_without_writing_to_source(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    tomorrow = PredictionTarget(Strategy.TOMORROW, 500).identity
    for profile, strategy, declared, target in (
        ("v1", "tomorrow", "v3", tomorrow),
        ("v1", "d25", "v1", tomorrow),
        ("v2", "tomorrow", "v2", PredictionTarget(Strategy.TOMORROW, 501).identity),
        ("v2", "d25", "v2", PredictionTarget(Strategy.D25, 100).identity),
        ("v3", "tomorrow", "v3", tomorrow),
        ("v3", "d25", "v3", None),
        ("v5", "tomorrow", "v5", tomorrow),
    ):
        pair = tmp_path / profile / strategy
        pair.mkdir(parents=True)
        if profile != "v3" or strategy != "tomorrow":
            (pair / "model.json").write_bytes(b"corrupted")
        if target is not None:
            (pair / "metadata.json").write_text(json.dumps({"profile": declared, "target": target}), encoding="utf-8")
    before = {p: p.read_bytes() for p in tmp_path.rglob("*") if p.is_file()}
    monkeypatch.setattr(sys, "argv", ["baseline", "--model-root", str(tmp_path)])
    assert model_baseline.Main() == 1
    summary = json.loads(capsys.readouterr().out)["summary"]
    assert summary["expected"] == 8 and summary["loaded"] == 0
    assert summary["quality_acceptance"] == "not_evaluated"
    assert [row["reason"] for row in summary["heads"]] == [
        "profile_mismatch", "strategy_mismatch", "target_mismatch", "invalid_artifact",
        "missing_model", "missing_metadata", "invalid_artifact", "missing_pair",
    ]
    assert before == {p: p.read_bytes() for p in tmp_path.rglob("*") if p.is_file()}


def test_probe_rejects_only_missing_requested_pair(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setattr(sys, "argv", ["baseline", "--model-root", str(tmp_path), "--pair", "v3/d25", "--probe"])
    assert model_baseline.Main() == 1
    summary = json.loads(capsys.readouterr().out)["summary"]
    assert summary["expected"] == 1 and summary["loaded"] == 0
    head, = summary["heads"]
    assert (head["profile"], head["strategy"], head["reason"]) == ("v3", "d25", "missing_pair")


@pytest.mark.parametrize("current", [True, False])
def test_d25_load_and_current_fit_contract_are_checked_separately(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, current: bool,
) -> None:
    target = PredictionTarget(Strategy.D25, 100)
    pair = tmp_path / "v1/d25"
    pair.mkdir(parents=True)
    (pair / "metadata.json").write_text(json.dumps({"profile": "v1", "target": target.identity}), encoding="utf-8")
    (pair / "model.json").write_bytes(b"{}")
    day = date(2026, 12, 31)
    quality = ModelQuality(
        datetime(2027, 1, 1, tzinfo=ZoneInfo("Asia/Shanghai")), day, day,
        ProbabilityCalibration("fixed_negative", -1.0, 0.0, 1.0, 2, 1, 0.5, False),
        day, day, 10, 0.25, 0.21, True,
    )
    publication = ModelPublicationIdentity(
        "v1", Strategy.D25, "a" * 64, "b" * 64, day, "c" * 64, "d" * 64, "a" * 64, quality,
    )
    threads = TrainingProfileThreads(2, 2, 2)
    expected = model_baseline._d25_contract("v1", threads)
    head = model_baseline._LoadedHead(
        publication, publication.model_hash, ("first", "second"), (day,), expected if current else "0" * 64,
    )
    monkeypatch.setattr(model_baseline, "_load_head", lambda *_: head)
    row = model_baseline.InspectModelPair(tmp_path, "v1", target, threads)
    assert row["training_history_hash"] == publication.training_history_hash
    validation = row["validation"]
    assert isinstance(validation, dict) and validation["brier"] > validation["baseline_brier"]
    if current:
        assert row["status"] == "loaded"
    else:
        assert row["status"] == "rejected" and row["reason"] == "training_contract_mismatch"
        assert row["expected_training_contract_hash"] == expected
