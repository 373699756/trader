"""Compare four D25 V2 tree fits on five rolling diagnostics without saving models or opening a holdout."""

from __future__ import annotations

import argparse
import json
import sqlite3
import sys
import time
from contextlib import closing
from dataclasses import asdict, dataclass
from datetime import date
from importlib.metadata import version
from pathlib import Path
from typing import NamedTuple

import numpy as np
from numpy.typing import NDArray

from scripts.training.samples.d25_tree_windows import PrepareTreeWindows, TreeWindows
from trader.infra.sqlite_codec import EncodeDate
from trader.training.domain.evaluation.selection_experiment import FixedBoardSeats, SELECTION_PORTFOLIO_POLICY
from trader.training.domain.production_diagnostic_dates import ProductionDiagnosticDatePlan
from trader.training.infra.d25.calibration import CalibrateD25Probability, CalibratedD25Probabilities
from trader.training.infra.d25.v2.contracts import V2_D25_HEAD
from trader.training.infra.research.study_algorithms import Check, Features, Scores, StudyMatrix
from trader.training.infra.research.study_trees import D25TreeScores
from trader.training.infra.sample_schema import D25_HIT_COLUMN

_ALGORITHMS = ("lightgbm_market", "lightgbm", "lightgbm_recent_market", "catboost_market")
_POLICY = SELECTION_PORTFOLIO_POLICY


@dataclass(frozen=True)
class _Day:
    number: int
    features: Features
    labels: NDArray[np.int8]
    industries: NDArray[np.int32]
    boards: tuple[str, ...]


@dataclass(frozen=True)
class _Fold:
    fitting: StudyMatrix
    prediction: StudyMatrix
    calibration_labels: NDArray[np.int8]
    validation_labels: NDArray[np.int8]
    boards: tuple[str, ...]


class _Seat(NamedTuple):
    position: int
    board: str


@dataclass(frozen=True)
class _Metrics:
    rows: int
    positives: int
    brier: float
    industries: int
    seats: int
    hits: int
    pending: int
    vacant: int
    daily_hits: tuple[int | None, ...]


def _read_days(windows: TreeWindows, check: Check) -> tuple[dict[date, _Day], tuple[str, ...]]:
    fields = V2_D25_HEAD.feature_manifest.names
    query = (
        f"SELECT {','.join(fields)},COALESCE({D25_HIT_COLUMN},-1),industry,board "
        "FROM samples WHERE trade_date=? ORDER BY code"
    )
    days: dict[date, _Day] = {}
    names: dict[str, int] = {}
    needed = {
        day for split in windows.splits
        for day in (*split.fitting_dates, *split.calibration_dates, *split.validation_dates)
    }
    def connect(path: Path) -> sqlite3.Connection:
        return sqlite3.connect(path.as_uri() + "?mode=ro&immutable=1", uri=True, timeout=5)

    windows.original.require_unchanged()
    windows.earlier.require_unchanged()
    with closing(connect(windows.original.path)) as original, closing(connect(windows.earlier.path)) as earlier:
        for index, day in enumerate(windows.calendar):
            if day not in needed:
                continue
            check()
            source = earlier if day < windows.first_original else original
            rows = source.execute(query, (EncodeDate(day),)).fetchall()
            features = np.asarray([row[:-3] for row in rows], dtype=np.float32)
            if not rows or not np.isfinite(features).all():
                raise ValueError("tree_comparison_day_invalid")
            days[day] = _Day(
                index, features, np.asarray([row[-3] for row in rows], dtype=np.int8),
                np.asarray([names.setdefault(row[-2], len(names)) for row in rows], dtype=np.int32),
                tuple(sys.intern(row[-1]) for row in rows) if day >= windows.splits[0].validation_dates[0] else (),
            )
    windows.original.require_unchanged()
    windows.earlier.require_unchanged()
    return days, tuple(names)


def _fold(days: dict[date, _Day], names: tuple[str, ...], split: ProductionDiagnosticDatePlan) -> _Fold:
    fit = tuple(days[day] for day in split.fitting_dates)
    calibration = tuple(days[day] for day in split.calibration_dates)
    validation = tuple(days[day] for day in split.validation_dates)
    # Rebuild category numbers solely from this fit, in industry name order.
    present = {int(key) for day in fit for key in np.unique(day.industries[day.labels >= 0])}
    mapping = np.full(len(names), -1, dtype=np.int32)
    for number, key in enumerate(sorted(present, key=names.__getitem__)):
        mapping[key] = number

    def matrix(parts: tuple[_Day, ...], *, blind: bool) -> StudyMatrix:
        selected = tuple(np.ones(len(day.labels), dtype=bool) if blind else day.labels >= 0 for day in parts)
        counts = [int(mask.sum()) for mask in selected]
        if not all(counts):
            raise ValueError("tree_comparison_empty_day")
        size = sum(counts)
        labels = np.full(size, -1, dtype=np.int8)
        features = np.empty((size, fit[0].features.shape[1]), dtype=np.float32)
        industries = np.empty(size, dtype=np.int32)
        dates = np.empty(size, dtype=np.int32)
        start = 0
        for day, mask, count in zip(parts, selected, counts, strict=True):
            rows = slice(start, start + count)
            if not blind:
                labels[rows] = day.labels[mask]
            features[rows] = day.features[mask]
            industries[rows] = mapping[day.industries[mask]]
            dates[rows] = day.number
            start += count
        return StudyMatrix(
            features, labels, np.full(size, np.nan, dtype=np.float32), dates, industries,
            np.full(size, -1, dtype=np.int8),
        )

    return _Fold(
        matrix(fit, blind=False), matrix(calibration + validation, blind=True),
        np.concatenate([day.labels for day in calibration]), np.concatenate([day.labels for day in validation]),
        tuple(board for day in validation for board in day.boards),
    )


def _predict(algorithm: str, fold: _Fold, check: Check) -> tuple[Scores, str]:
    check()
    raw = D25TreeScores(algorithm, fold.fitting, fold.prediction, check)
    n = len(fold.calibration_labels)
    if np.isinf(raw).any() or raw.shape != fold.prediction.labels.shape:
        raise ValueError("tree_comparison_scores_invalid")
    usable = np.isfinite(raw[:n]) & (fold.calibration_labels >= 0)
    if len(np.unique(fold.prediction.dates[:n][usable])) != 20:
        raise ValueError("tree_comparison_calibration_incomplete")
    calibration = CalibrateD25Probability(
        "v2", raw[:n][usable], fold.calibration_labels[usable].astype(np.float64), check,
    )
    return CalibratedD25Probabilities(raw[n:], calibration.weights, allow_missing=True), calibration.method


def _metrics(fold: _Fold, probabilities: Scores) -> _Metrics:
    labels = fold.validation_labels
    start = len(fold.calibration_labels)
    dates = fold.prediction.dates[start:]
    available = np.isfinite(probabilities)
    observed = available & (labels >= 0)
    if not observed.any():
        raise ValueError("tree_comparison_no_labeled_scores")
    winners: list[int] = []
    daily: list[int | None] = []
    for day in np.unique(dates):
        eligible = np.flatnonzero((dates == day) & available)
        ordered = eligible[np.argsort(-probabilities[eligible], kind="stable")]
        seats = FixedBoardSeats(
            tuple(_Seat(int(i), fold.boards[i]) for i in ordered), _POLICY.top_k, _POLICY.max_per_board,
        )
        chosen = [item.position for item in seats]
        winners.extend(chosen)
        settled = len(chosen) == _POLICY.top_k and np.all(labels[chosen] >= 0)
        daily.append(int(labels[chosen].sum()) if settled else None)
    return _Metrics(
        int(observed.sum()), int(labels[observed].sum()), float(np.mean((probabilities[observed] - labels[observed]) ** 2)),
        len(np.unique(fold.prediction.industries[start:][observed])), len(winners), int((labels[winners] == 1).sum()),
        int((labels[winners] < 0).sum()), len(daily) * _POLICY.top_k - len(winners), tuple(daily),
    )


def _compare(split: ProductionDiagnosticDatePlan, fold: _Fold, check: Check) -> dict[str, object]:
    probabilities: dict[str, Scores] = {}
    methods: dict[str, str] = {}
    seconds: dict[str, float] = {}
    for algorithm in _ALGORITHMS:
        started = time.monotonic()
        print(split.validation_dates[0], algorithm, "started", file=sys.stderr, flush=True)
        probabilities[algorithm], methods[algorithm] = _predict(algorithm, fold, check)
        seconds[algorithm] = round(time.monotonic() - started, 3)
        print(split.validation_dates[0], algorithm, seconds[algorithm], file=sys.stderr, flush=True)
    common = np.isfinite(np.stack(tuple(probabilities.values()))).all(axis=0)
    return {
        "fit": [str(split.fitting_dates[0]), str(split.fitting_dates[-1])],
        "calibration": [str(split.calibration_dates[0]), str(split.calibration_dates[-1])],
        "validation": [str(day) for day in split.validation_dates],
        "fit_rows": len(fold.fitting.labels), "validation_rows": len(fold.validation_labels),
        "labeled_rows": int((fold.validation_labels >= 0).sum()), "calibration_methods": methods,
        "fit_cal_predict_seconds": seconds,
        "full": {name: asdict(_metrics(fold, p)) for name, p in probabilities.items()},
        "common": {name: asdict(_metrics(fold, np.where(common, p, np.nan))) for name, p in probabilities.items()},
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, required=True)
    parser.add_argument("--samples", type=Path, required=True, help="Absolute path of sealed D25 V2 diagnostic cache")
    parser.add_argument("--prefix", type=Path, required=True, help="Independent absolute path for the earlier samples")
    args = parser.parse_args()
    versions = {name: version(name) for name in ("numpy", "lightgbm", "catboost")}
    deadline = time.monotonic() + 10_800

    def check() -> None:
        if time.monotonic() >= deadline:
            raise TimeoutError("tree_comparison_timeout")

    windows = PrepareTreeWindows(args.config, args.samples, args.prefix, deadline)
    print("overlap_verified", windows.overlap_rows, file=sys.stderr, flush=True)
    days, names = _read_days(windows, check)
    results = []
    for split in windows.splits:
        check()
        results.append(_compare(split, _fold(days, names, split), check))
    check()
    print(json.dumps({
        "input_hash": windows.input_hash, "original_identity": windows.original.identity,
        "earlier_identity": windows.earlier.identity, "overlap_rows": windows.overlap_rows,
        "versions": versions, "features": V2_D25_HEAD.feature_manifest.names, "precision": "float32",
        "top_k": _POLICY.top_k, "max_per_board": _POLICY.max_per_board, "folds": results,
    }, allow_nan=False))


if __name__ == "__main__":
    main()
