"""Rolling D25 diagnostics must keep future industries and labels out of the fitted model."""

import sqlite3
from contextlib import closing
from dataclasses import replace
from datetime import date, timedelta
from pathlib import Path

import numpy as np
import pytest

from scripts.training.models.d25_tree_comparison import _Day, _Fold, _fold, _metrics
from scripts.training.samples.d25_tree_windows import TreeDatePlans, _verify_overlap
from trader.infra.sqlite_codec import EncodeDate


def _calendar() -> tuple[date, ...]:
    return tuple(date(2020, 1, 1) + timedelta(days=i) for i in range(1180))


def test_five_windows_are_adjacent_and_reserve_t5_at_each_cutoff() -> None:
    calendar = _calendar()
    splits = TreeDatePlans(calendar)
    assert tuple(day for split in splits for day in split.validation_dates) == calendar[-105:-5]
    for split in splits:
        assert (len(split.fitting_dates), len(split.calibration_dates), len(split.validation_dates)) == (750, 20, 20)
        assert calendar.index(split.calibration_dates[0]) - calendar.index(split.fitting_dates[-1]) == 31
        assert calendar.index(split.validation_dates[0]) - calendar.index(split.calibration_dates[-1]) == 6
        assert calendar.index(split.source_cutoff) - calendar.index(split.validation_dates[-1]) == 5


def _fixture() -> _Fold:
    calendar = _calendar()
    split = TreeDatePlans(calendar)[0]
    day = _Day(
        0, np.zeros((8, 9), dtype=np.float32), np.array([1, 1, 1, 1, 0, 0, 1, -1], dtype=np.int8),
        np.array([0, 0, 0, 0, 1, 1, 1, 2], dtype=np.int32), ("main",) * 5 + ("star",) * 3,
    )
    days = {d: replace(day, number=i) for i, d in enumerate(calendar)}
    return _fold(days, ("Z", "B", "A"), split)


def test_unknown_industry_in_unsettled_row_does_not_enter_training_or_predictions() -> None:
    fold = _fixture()
    assert len(fold.fitting.labels) == 750 * 7
    np.testing.assert_array_equal(fold.fitting.industries[:7], [1, 1, 1, 1, 0, 0, 0])
    assert np.all(fold.prediction.labels == -1)
    assert np.all(fold.prediction.industries[7::8] == -1)
    assert len(fold.validation_labels) == len(fold.calibration_labels) == 160


def test_fixed_seats_keep_stable_ties_board_limit_and_unsettled_rows() -> None:
    fold = _fixture()
    probabilities = np.tile(np.array([0.5] * 7 + [np.nan]), 20)
    full = _metrics(fold, probabilities)
    assert (full.seats, full.hits, full.pending, full.vacant) == (120, 100, 0, 0)
    assert full.daily_hits == (5,) * 20
    assert full.brier == 0.25
    fold.validation_labels[0] = -1
    partial = _metrics(fold, probabilities)
    assert (partial.seats, partial.hits, partial.pending, partial.rows) == (120, 99, 1, 139)
    assert partial.daily_hits[0] is None
    probabilities[6] = np.nan
    assert _metrics(fold, probabilities).vacant == 1


def test_overlap_requires_complete_row_equality(tmp_path: Path) -> None:
    first, second = tmp_path / "first.db", tmp_path / "second.db"
    overlap = _calendar()[:5]
    for path in (first, second):
        with closing(sqlite3.connect(path, timeout=5)) as db, db:
            db.execute("CREATE TABLE samples(trade_date INTEGER,code TEXT,label INTEGER)")
            db.executemany("INSERT INTO samples VALUES (?,'000001',0)", [(EncodeDate(d),) for d in overlap])
    assert _verify_overlap(first, second, overlap) == 5
    with closing(sqlite3.connect(first, timeout=5)) as db, db:
        db.execute("UPDATE samples SET label=1 WHERE trade_date=?", (EncodeDate(overlap[-1]),))
    with pytest.raises(ValueError, match="tree_sample_overlap_mismatch"):
        _verify_overlap(first, second, overlap)
