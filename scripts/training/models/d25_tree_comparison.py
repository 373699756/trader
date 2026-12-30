"""Compare D25 V2 trees on five rolling diagnostics without saving models or opening a holdout."""

from __future__ import annotations

import argparse
import json
import sys
import time
from dataclasses import asdict, dataclass
from datetime import date
from importlib.metadata import version
from pathlib import Path
from typing import NamedTuple

import numpy as np
from numpy.typing import NDArray

from scripts.training.samples.d25_tree_windows import PrepareTreeWindows, TreeWindows
from trader.infra.sqlite_codec import EncodeDate
from trader.recommendation.domain.market.feature_contracts import BuildV2D25Features
from trader.training.domain.evaluation.selection_experiment import SELECTION_PORTFOLIO_POLICY, FixedBoardSeats
from trader.training.domain.production_diagnostic_dates import ProductionDiagnosticDatePlan
from trader.training.infra.d25.calibration import CalibrateD25Probability, CalibratedD25Probabilities
from trader.training.infra.fitting_settings import LightGBMFittingParameters
from trader.training.infra.research.study_algorithms import Check, Features, Scores, StudyMatrix
from trader.training.infra.research.study_trees import D25TreeScores
from trader.training.infra.sample_schema import D25_CLASS_COLUMN

_ALGORITHMS = ("lightgbm_market", "lightgbm", "lightgbm_recent_market", "catboost_market")
_INDUSTRY_PAIR = ("lightgbm", "lightgbm_recent")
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


def _feature_names(windows: TreeWindows) -> tuple[str, ...]:
    return BuildV2D25Features(len(windows.splits[-1].warmup_dates)).model.names


def _read_days(windows: TreeWindows, check: Check) -> tuple[dict[date, _Day], tuple[str, ...]]:
    fields = _feature_names(windows)
    query = (
        f"SELECT {','.join(fields)},COALESCE({D25_CLASS_COLUMN}=2,-1),industry,board "
        "FROM samples WHERE trade_date=? ORDER BY code"
    )
    days: dict[date, _Day] = {}
    names: dict[str, int] = {}
    needed = {
        day for split in windows.splits
        for day in (*split.fitting_dates, *split.calibration_dates, *split.validation_dates)
    }
    with windows.original.open() as original, windows.earlier.open() as earlier:
        for index, day in enumerate(windows.calendar):
            if day not in needed:
                continue
            check()
            source = earlier if day < windows.first_original else original
            rows = source.run(query, (EncodeDate(day),)).fetchall()
            features = np.asarray([row[:-3] for row in rows], dtype=np.float32)
            if not rows or not np.isfinite(features).all():
                raise ValueError("tree_comparison_day_invalid")
            days[day] = _Day(
                index, features, np.asarray([row[-3] for row in rows], dtype=np.int8),
                np.asarray([names.setdefault(row[-2], len(names)) for row in rows], dtype=np.int32),
                tuple(sys.intern(row[-1]) for row in rows) if day >= windows.splits[0].validation_dates[0] else (),
            )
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


def _predict(
    algorithm: str, fold: _Fold, check: Check, tree: LightGBMFittingParameters,
) -> tuple[Scores, str, NDArray[np.bool_]]:
    check()
    raw = D25TreeScores(algorithm, fold.fitting, fold.prediction, check, tree=tree)
    n = len(fold.calibration_labels)
    if np.isinf(raw).any() or raw.shape != fold.prediction.labels.shape:
        raise ValueError("tree_comparison_scores_invalid")
    usable = np.isfinite(raw[:n]) & (fold.calibration_labels >= 0)
    if not np.array_equal(np.unique(fold.prediction.dates[:n][usable]), np.unique(fold.prediction.dates[:n])):
        raise ValueError("tree_comparison_calibration_incomplete")
    calibration = CalibrateD25Probability(
        "v2", raw[:n][usable], fold.calibration_labels[usable].astype(np.float64), check,
    )
    probabilities = CalibratedD25Probabilities(raw[n:], calibration.weights, allow_missing=True)
    if not np.array_equal(np.isfinite(probabilities), np.isfinite(raw[n:])):
        raise ValueError("tree_comparison_calibration_lost_scores")
    return probabilities, calibration.method, np.isfinite(raw)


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


def _paired_days(control: _Metrics, recent: _Metrics) -> dict[str, int]:
    pairs = [
        (left, right) for left, right in zip(control.daily_hits, recent.daily_hits, strict=True)
        if left is not None and right is not None
    ]
    return {
        "settled_days": len(pairs),
        "excluded_days": len(control.daily_hits) - len(pairs),
        "control_hits": sum(left for left, _ in pairs),
        "recent_hits": sum(right for _, right in pairs),
        "recent_wins": sum(right > left for left, right in pairs),
        "ties": sum(right == left for left, right in pairs),
        "recent_losses": sum(right < left for left, right in pairs),
    }


def _compare(
    split: ProductionDiagnosticDatePlan, fold: _Fold, check: Check, *, industry_recency: bool, tree: LightGBMFittingParameters,
) -> dict[str, object]:
    probabilities: dict[str, Scores] = {}
    methods: dict[str, str] = {}
    seconds: dict[str, float] = {}
    control_coverage = None
    for algorithm in (_INDUSTRY_PAIR if industry_recency else _ALGORITHMS):
        started = time.monotonic()
        print(split.validation_dates[0], algorithm, "started", file=sys.stderr, flush=True)
        probabilities[algorithm], methods[algorithm], coverage = _predict(algorithm, fold, check, tree)
        if industry_recency:
            if control_coverage is None:
                control_coverage = coverage
            elif not np.array_equal(control_coverage, coverage):
                raise ValueError("tree_comparison_industry_coverage_changed")
        seconds[algorithm] = round(time.monotonic() - started, 3)
        print(split.validation_dates[0], algorithm, seconds[algorithm], file=sys.stderr, flush=True)
    metrics = {name: _metrics(fold, p) for name, p in probabilities.items()}
    full = {name: asdict(item) for name, item in metrics.items()}
    result: dict[str, object] = {
        "fit": [str(split.fitting_dates[0]), str(split.fitting_dates[-1])],
        "calibration": [str(split.calibration_dates[0]), str(split.calibration_dates[-1])],
        "validation": [str(day) for day in split.validation_dates],
        "fit_rows": len(fold.fitting.labels), "validation_rows": len(fold.validation_labels),
        "labeled_rows": int((fold.validation_labels >= 0).sum()), "calibration_methods": methods,
        "fit_cal_predict_seconds": seconds,
        "full": full,
    }
    if industry_recency:
        result["common"] = full
        result["paired_days"] = _paired_days(metrics["lightgbm"], metrics["lightgbm_recent"])
    else:
        common = np.isfinite(np.stack(tuple(probabilities.values()))).all(axis=0)
        result["common"] = {
            name: asdict(_metrics(fold, np.where(common, p, np.nan))) for name, p in probabilities.items()
        }
    return result


def Main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--config", type=Path, required=True)
    parser.add_argument("--samples", type=Path, required=True, help="Absolute path of sealed D25 V2 diagnostic cache")
    parser.add_argument("--prefix", type=Path, required=True, help="Independent absolute path for the earlier samples")
    parser.add_argument(
        "--industry-recency", action="store_true",
        help="Only compare equal and 250-session half-life weights in per-industry LightGBM fits",
    )
    args = parser.parse_args()
    packages = ("numpy", "lightgbm") if args.industry_recency else ("numpy", "lightgbm", "catboost")
    versions = {name: version(name) for name in packages}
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
        results.append(_compare(
            split, _fold(days, names, split), check, industry_recency=args.industry_recency, tree=windows.tree,
        ))
    check()
    summary = {
        "tree_settings": asdict(windows.tree), "objective": "binary",
        "input_hash": windows.input_hash, "original_identity": windows.original.identity,
        "earlier_identity": windows.earlier.identity, "overlap_rows": windows.overlap_rows,
        "versions": versions, "features": _feature_names(windows), "precision": "float32",
        "top_k": _POLICY.top_k, "max_per_board": _POLICY.max_per_board, "folds": results,
    }
    print(json.dumps({"status": "passed", "summary": summary}, allow_nan=False))
    return 0
