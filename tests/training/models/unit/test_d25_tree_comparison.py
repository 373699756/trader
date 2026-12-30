"""Rolling D25 diagnostics must keep future industries and labels out of the fitted model."""

import json
import sqlite3
import sys
from dataclasses import replace
from datetime import date, timedelta
from pathlib import Path
from unittest.mock import Mock

import numpy as np
import pytest

from scripts.core.contracts import DiagnosticResult
from scripts.core.projections import BuildReport
from scripts.training.models import d25_tree_comparison as comparison
from scripts.training.models.d25_tree_comparison import _Day, _Fold, _fold, _metrics
from scripts.training.samples.d25_tree_windows import TreeDatePlans, _SealedSample, _verify_overlap
from tests.helpers.shared.configuration import SQLitePolicyFixture
from tests.training.study_settings import StudySettingsFixture
from trader.infra.sqlite_codec import EncodeDate
from trader.infra.sqlite_connection import SQLiteConnectionOptions, SQLiteSession, SQLiteTransaction
from trader.training.infra.training_settings import LoadD25TrainingSettings


def _calendar() -> tuple[date, ...]:
    return tuple(date(2020, 1, 1) + timedelta(days=i) for i in range(800))


def test_tree_worker_retains_all_fold_results_in_the_public_report(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    settings = LoadD25TrainingSettings(Path.cwd(), "v2")
    windows = Mock(tree=settings.fitting, input_hash="input", overlap_rows=8, splits=TreeDatePlans(_calendar(), settings))
    windows.original.identity = "original"
    windows.earlier.identity = "earlier"
    folds = [{"fold": index} for index in range(5)]
    monkeypatch.setattr(sys, "argv", ["worker", "--config", "config", "--samples", "samples", "--prefix", "earlier"])
    monkeypatch.setattr(comparison, "version", lambda name: "fixture")
    monkeypatch.setattr(comparison, "PrepareTreeWindows", Mock(return_value=windows))
    monkeypatch.setattr(comparison, "_read_days", Mock(return_value=({}, ())))
    monkeypatch.setattr(comparison, "_fold", Mock())
    monkeypatch.setattr(comparison, "_compare", Mock(side_effect=folds))
    assert comparison.Main() == 0
    result = DiagnosticResult("d25-tree-comparison", 0, 1.0, json.loads(capsys.readouterr().out), None)
    report = BuildReport(result.name, (result,))
    assert report["status"] == "passed"
    checks = report["checks"]
    assert isinstance(checks, list)
    summary = checks[0]["summary"]
    assert (summary["original_identity"], summary["earlier_identity"], summary["overlap_rows"]) == ("original", "earlier", 8)
    assert summary["folds"] == folds
    assert tuple(summary["features"]) == settings.d25_feature_ids


def test_five_windows_are_adjacent_and_reserve_t5_at_each_cutoff() -> None:
    calendar = _calendar()
    splits = TreeDatePlans(calendar, LoadD25TrainingSettings(Path.cwd(), "v2"))
    assert tuple(day for split in splits for day in split.validation_dates) == calendar[-95:-5]
    for split in splits:
        assert (len(split.fitting_dates), len(split.calibration_dates), len(split.validation_dates)) == (500, 18, 18)
        assert calendar.index(split.calibration_dates[0]) - calendar.index(split.fitting_dates[-1]) == 6
        assert calendar.index(split.validation_dates[0]) - calendar.index(split.calibration_dates[-1]) == 6
        assert calendar.index(split.source_cutoff) - calendar.index(split.validation_dates[-1]) == 5


def _fixture() -> _Fold:
    calendar = _calendar()
    settings = LoadD25TrainingSettings(Path.cwd(), "v2")
    split = TreeDatePlans(calendar, settings)[0]
    day = _Day(
        0, np.zeros((8, len(settings.d25_feature_ids)), dtype=np.float32), np.array([1, 1, 1, 1, 0, 0, 1, -1], dtype=np.int8),
        np.array([0, 0, 0, 0, 1, 1, 1, 2], dtype=np.int32), ("main",) * 5 + ("star",) * 3,
    )
    days = {d: replace(day, number=i) for i, d in enumerate(calendar)}
    return _fold(days, ("Z", "B", "A"), split)


def test_unknown_industry_in_unsettled_row_does_not_enter_training_or_predictions() -> None:
    fold = _fixture()
    assert len(fold.fitting.labels) == 500 * 7
    np.testing.assert_array_equal(fold.fitting.industries[:7], [1, 1, 1, 1, 0, 0, 0])
    assert np.all(fold.prediction.labels == -1)
    assert np.all(fold.prediction.industries[7::8] == -1)
    assert len(fold.validation_labels) == len(fold.calibration_labels) == 144


def test_fixed_seats_keep_stable_ties_board_limit_and_unsettled_rows() -> None:
    fold = _fixture()
    probabilities = np.tile(np.array([0.5] * 7 + [np.nan]), 18)
    full = _metrics(fold, probabilities)
    assert (full.seats, full.hits, full.pending, full.vacant) == (108, 90, 0, 0)
    assert full.daily_hits == (5,) * 18
    assert full.brier == 0.25
    fold.validation_labels[0] = -1
    partial = _metrics(fold, probabilities)
    assert (partial.seats, partial.hits, partial.pending, partial.rows) == (108, 89, 1, 125)
    assert partial.daily_hits[0] is None
    probabilities[6] = np.nan
    assert _metrics(fold, probabilities).vacant == 1


def test_recency_pair_excludes_unsettled_or_vacant_days_on_either_side() -> None:
    metrics = _metrics(_fixture(), np.tile(np.array([0.5] * 7 + [np.nan]), 18))
    control = replace(metrics, daily_hits=(None, 4, 0, 3, 5))
    recent = replace(metrics, daily_hits=(6, None, 2, 3, 4))
    assert comparison._paired_days(control, recent) == {
        "settled_days": 3, "excluded_days": 2, "control_hits": 8, "recent_hits": 9,
        "recent_wins": 1, "ties": 1, "recent_losses": 1,
    }


@pytest.mark.parametrize("industry_recency", [False, True])
def test_recency_pair_does_not_change_default_comparison(
    monkeypatch: pytest.MonkeyPatch, industry_recency: bool,
) -> None:
    scores = Mock(return_value=np.tile(np.array([0.9, 0.1, 0.3, 0.2, 0.7, 0.1, 0.8, np.nan]), 36))
    monkeypatch.setattr(comparison, "D25TreeScores", scores)
    split = TreeDatePlans(_calendar(), LoadD25TrainingSettings(Path.cwd(), "v2"))[0]
    result = comparison._compare(split, _fixture(), lambda: None, tree=StudySettingsFixture().v2, industry_recency=industry_recency)
    algorithms = tuple(call.args[0] for call in scores.call_args_list)
    if industry_recency:
        assert algorithms == ("lightgbm", "lightgbm_recent")
        assert result["full"] == result["common"]
        assert "paired_days" in result
    else:
        assert algorithms == ("lightgbm_market", "lightgbm", "lightgbm_recent_market", "catboost_market")
        assert "paired_days" not in result


@pytest.mark.parametrize("start", [0, 144])
def test_recency_pair_rejects_different_rows_even_for_equal_coverage_counts(
    monkeypatch: pytest.MonkeyPatch, start: int,
) -> None:
    control = np.tile(np.array([0.9, 0.1, 0.3, 0.2, 0.7, 0.1, 0.8, np.nan]), 36)
    recent = control.copy()
    control[start] = np.nan
    recent[start + 1] = np.nan
    monkeypatch.setattr(comparison, "D25TreeScores", Mock(side_effect=[control, recent]))
    with pytest.raises(ValueError, match="tree_comparison_industry_coverage_changed"):
        split = TreeDatePlans(_calendar(), LoadD25TrainingSettings(Path.cwd(), "v2"))[0]
        comparison._compare(split, _fixture(), lambda: None, tree=StudySettingsFixture().v2, industry_recency=True)


def _sealed_sample(path: Path) -> _SealedSample:
    stamp = path.stat()
    policy = replace(SQLitePolicyFixture(), connection_timeout_seconds=0.25)
    return _SealedSample(path, "fixture", stamp.st_ino, stamp.st_ctime_ns, policy)


def test_sealed_sample_is_read_only_and_uses_the_selected_timeout(tmp_path: Path) -> None:
    path = tmp_path / "sealed.db"
    with SQLiteSession(path, SQLiteConnectionOptions(journal_mode="WAL")) as db, SQLiteTransaction(db):
        db.run("CREATE TABLE samples(code TEXT)")
    sample = _sealed_sample(path)
    with sample.open() as reader:
        assert reader.run("PRAGMA busy_timeout").require_one()[0] == 250
        assert reader.run("PRAGMA query_only").require_one()[0] == 1
        assert reader.run("SELECT COUNT(*) FROM samples").require_one()[0] == 0
        assert tuple(tmp_path.iterdir()) == (path,)
        with pytest.raises(sqlite3.OperationalError, match="readonly"):
            reader.run("DELETE FROM samples")


def test_overlap_requires_complete_row_equality(tmp_path: Path) -> None:
    first, second = tmp_path / "first.db", tmp_path / "second.db"
    overlap = _calendar()[:5]
    for path in (first, second):
        with SQLiteSession(path) as db, SQLiteTransaction(db):
            db.run("CREATE TABLE samples(trade_date INTEGER,code TEXT,label INTEGER)")
            db.run_many("INSERT INTO samples VALUES (?,'000001',0)", [(EncodeDate(d),) for d in overlap])
    original = _sealed_sample(second)
    assert _verify_overlap(_sealed_sample(first), original, overlap) == 5
    with SQLiteSession(first) as db, SQLiteTransaction(db):
        db.run("UPDATE samples SET label=1 WHERE trade_date=?", (EncodeDate(overlap[-1]),))
    with pytest.raises(ValueError, match="tree_sample_overlap_mismatch"):
        _verify_overlap(_sealed_sample(first), original, overlap)
