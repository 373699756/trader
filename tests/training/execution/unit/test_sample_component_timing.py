"""Verify sample receipts using in-memory price rows, without fitting any models."""

from dataclasses import replace
from datetime import date, timedelta
from pathlib import Path

import pytest

from scripts.training.samples.sample_component_timing import MeasureTomorrowV5, TomorrowV5Measurement
from scripts.training.samples.shared_scan import ComparePublishedWindows
from tests.helpers.training.synthetic_history import ROOT
from trader.download.domain.history_revision import HistoryTrainingPoint, HistoryTrainingRow
from trader.infra.settings import LoadRuntimeSettings
from trader.infra.settings.data_paths import DataPaths
from trader.recommendation.domain.market.v5.features import SEQUENCE_STEPS
from trader.recommendation.domain.outcomes.prediction_target import PredictionTarget
from trader.recommendation.domain.publication.models import Strategy
from trader.training.infra.tomorrow.dates import TomorrowWindows
from trader.training.infra.tomorrow.settings import LoadTomorrowFitSettings


def _measure(
    *, reuse: bool = False, prefix_rows: int | None = None, sparse_prefix: bool = False,
    sparse_signal: bool = False, final_close: float = 101.0, empty: bool = False,
) -> TomorrowV5Measurement:
    window = TomorrowWindows(LoadTomorrowFitSettings(ROOT, "v5"))
    sessions = 2 + SEQUENCE_STEPS + 1 + window.fitting + window.reserve + 1
    dates = tuple(date(2024, 1, 1) + timedelta(days=i) for i in range(sessions))
    rows = []
    for day in dates:
        close = final_close if day == dates[-1] else 100.0
        point = HistoryTrainingPoint(
            day, close, 1_000_000.0, 100.0, 103.0, 99.0, 10_000.0,
            raw_open=None if empty else 100.0, raw_high=103.0, raw_low=99.0,
            raw_close_price=close, raw_preclose=100.0,
        )
        rows.append(HistoryTrainingRow("600001", day, "main", None, point, "complete"))
        if (sparse_prefix and day == dates[0]) or (sparse_signal and day == dates[-2]):
            continue
        rows.append(HistoryTrainingRow("600002", day, "main", None, point, "complete"))
    return MeasureTomorrowV5(
        ROOT, rows, dates, 2, PredictionTarget(Strategy.TOMORROW, 500),
        reuse_sequence_steps=reuse, expected_prefix_rows=prefix_rows,
    )


def test_sparse_receipt_matches_full_rebuild_and_detects_same_class_return_change() -> None:
    dense = _measure()
    baseline = _measure(prefix_rows=3, sparse_prefix=True, sparse_signal=True)
    reused = _measure(prefix_rows=3, sparse_prefix=True, sparse_signal=True, reuse=True)
    assert baseline["prefix_rows"] == reused["prefix_rows"] == 3
    assert baseline["samples"] == reused["samples"] == dense["samples"] - 1
    assert baseline["numeric_hash"] == reused["numeric_hash"]
    # Only the final label day's close changes. Both outcomes remain in the middle class.
    assert dense["numeric_hash"] != _measure(final_close=102.0)["numeric_hash"]


def test_sparse_receipt_requires_verified_prefix_and_nonempty_signals() -> None:
    with pytest.raises(ValueError, match="prefix_mismatch"):
        _measure(sparse_prefix=True)
    with pytest.raises(ValueError, match="prefix_mismatch"):
        _measure(sparse_prefix=True, prefix_rows=4)
    with pytest.raises(ValueError, match="fixture_incomplete"):
        _measure(sparse_signal=True)
    with pytest.raises(ValueError, match="fixture_incomplete"):
        _measure(empty=True, prefix_rows=4)


def test_published_comparison_rejects_unbounded_runs_and_protected_roots_before_reading(tmp_path: Path) -> None:
    runtime = replace(
        LoadRuntimeSettings(ROOT / "config/runtime.json", offline=True),
        data_paths=DataPaths(tmp_path / "data"), runtime_dir=tmp_path / "runtime",
    )
    for scratch in (ROOT, runtime.data_paths.root, runtime.runtime_dir, tmp_path):
        with pytest.raises(ValueError, match="overlaps_product_checkout"):
            ComparePublishedWindows(runtime, scratch, stocks=2, rounds=1)
    for stocks, rounds in ((1, 1), (129, 1), (2, 0), (2, 11), (2, True)):
        with pytest.raises(ValueError, match="invalid_dimensions"):
            ComparePublishedWindows(runtime, tmp_path / "scratch", stocks=stocks, rounds=rounds)
    assert not tuple(tmp_path.iterdir())
