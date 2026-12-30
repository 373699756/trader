"""Paired, price-only Tomorrow V3 diagnostics on a fixed development sub-universe."""

from __future__ import annotations

import time
from collections.abc import Callable, Iterable, Iterator
from contextlib import closing
from dataclasses import asdict, dataclass, replace
from datetime import date
from hashlib import sha256
from pathlib import Path

import numpy as np

from scripts.training.models.study_implementation import StudyImplementationIdentity
from trader.bootstrap import BuildSQLitePolicy
from trader.download.domain.history_revision import HistoryTrainingRow
from trader.download.infra.history_partition_repack import RequireHistoryRepackIdle
from trader.infra.settings import RuntimeSettings
from trader.recommendation.domain.market.tomorrow_probability import TOMORROW_FEATURE_NAMES
from trader.recommendation.domain.publication.models import Strategy
from trader.training.domain.evaluation.research_identity import CanonicalResearchHash
from trader.training.domain.evaluation.research_plan import ResearchExecutionPlan
from trader.training.domain.evaluation.study_schedule import (
    RollingStudySplits,
    StudyCandidate,
    StudyEvaluationDates,
    StudySplit,
)
from trader.training.infra.fitting_settings import LightGBMFittingParameters
from trader.training.infra.probability_calibration import CalibratedOutcomes, FitOutcomeCalibration
from trader.training.infra.ranking import FitDailyRanker
from trader.training.infra.research_settings import LoadResearchPlan
from trader.training.infra.tomorrow import training
from trader.training.infra.tomorrow.settings import LoadTomorrowFitSettings
from trader.training.infra.tomorrow.tree import TomorrowTreeScores

_PRIOR = 20
_EXTRA = ("return_1d", "return_5d", "volume_to_5d_average", "volatility_20d")


def ResolutionSplits(
    calendar: tuple[date, ...], plan: ResearchExecutionPlan, fit_dates: int,
) -> tuple[StudySplit, ...]:
    target = plan.prediction_targets.for_profile("v3", Strategy.TOMORROW)
    settings = plan.settings
    if (
        target.threshold_bps != 500 or settings.terminal_holdout_sessions < 200
        or settings.tomorrow_embargo_sessions < 5
    ):
        raise ValueError("tomorrow_rank_resolution_isolation_invalid")
    evaluation = StudyEvaluationDates(
        calendar, (), settings.evaluation_sessions, plan, strategies=frozenset({Strategy.TOMORROW}),
    )
    control = StudyCandidate("v3", target, "lambdarank", fit_dates, ())
    splits = RollingStudySplits(control, calendar, evaluation, 3, plan)
    if not splits or len(evaluation) != settings.evaluation_sessions or calendar.index(splits[0].fitting[0]) < _PRIOR:
        raise ValueError("tomorrow_rank_resolution_history_insufficient")
    return splits


def _capture(
    rows: Iterable[HistoryTrainingRow], dates: tuple[date, ...], columns: dict[int, int],
    closes: np.ndarray, volumes: np.ndarray, check: Callable[[], None],
) -> Iterator[HistoryTrainingRow]:
    positions = {day: index for index, day in enumerate(dates)}
    last = None
    for row in rows:
        if last != row.trade_date:
            last = row.trade_date
            check()
        day = positions[row.trade_date]
        column = columns[int(row.code)]
        point = row.point
        if point is not None and row.cell_status == "complete":
            close, volume = point.qfq_close_price, point.raw_volume
            if point.qfq_reconstruction_anchor is None and close is not None and close > 0:
                closes[day, column] = close
            if volume is not None and volume >= 0:
                volumes[day, column] = volume
        if day >= _PRIOR:
            yield row


def SignalFeatures(closes: np.ndarray, volumes: np.ndarray, day: int, indices: np.ndarray) -> np.ndarray:
    """Use the signal close and preceding sessions only. Gaps remain missing, without dropping any stock."""
    if day < _PRIOR:
        raise ValueError("tomorrow_rank_resolution_warmup_missing")
    prices = closes[day - _PRIOR:day + 1, indices]
    volume_mean = volumes[day - 5:day, indices].mean(axis=0)
    ratio = np.divide(
        volumes[day, indices], volume_mean, out=np.full(len(indices), np.nan), where=volume_mean > 0,
    )
    returns = prices[1:] / prices[:-1] - 1
    return np.column_stack((returns[-1], prices[-1] / prices[-6] - 1, ratio, returns.std(axis=0)))


def _read_samples(
    source: training.TomorrowHistoryInput, codes: tuple[str, ...], dates: tuple[date, ...],
    plan: ResearchExecutionPlan, check: Callable[[], None],
) -> tuple[training._Samples, training._Samples]:
    columns = {int(code): index for index, code in enumerate(codes)}
    closes = np.full((len(dates), len(codes)), np.nan)
    volumes = np.full_like(closes, np.nan)
    calendar = dates[_PRIOR:]
    target = plan.prediction_targets.for_profile("v3", Strategy.TOMORROW)
    with closing(source.reader.iter_training_rows(
        source.state.snapshot, dates, codes, industry_snapshot=None,
    )) as rows:
        captured = _capture(rows, dates, columns, closes, volumes, check)
        samples = training._collect_samples(captured, calendar, (len(calendar) - 1) * len(codes), check, target)
    extra = np.empty((len(samples.labels), len(_EXTRA)))
    for day in range(len(calendar) - 1):
        section = samples.rows(day, day + 1)
        indices = np.array([columns[int(code)] for code in samples.codes[section]], dtype=int)
        if not len(indices):
            raise ValueError("tomorrow_rank_resolution_empty_day")
        extra[section] = SignalFeatures(closes, volumes, day + _PRIOR, indices)
    return samples, replace(samples, features=np.column_stack((samples.features, extra)))


@dataclass(frozen=True, slots=True)
class ResolutionMetrics:
    candidates: int
    distinct_raw: int
    distinct_probabilities: int
    maximum_tied: int
    six_equal: bool


def MeasureResolution(raw: np.ndarray, probabilities: np.ndarray, boards: np.ndarray) -> ResolutionMetrics:
    """Count exact ties before any display rounding and apply the production board cap."""
    if not len(raw) or raw.shape != probabilities.shape or raw.shape != boards.shape:
        raise ValueError("tomorrow_rank_resolution_shapes_invalid")
    best = probabilities == probabilities.max()
    eligible = np.minimum(np.bincount(boards[best]), training._BOARD_SEATS).sum()
    return ResolutionMetrics(
        len(raw), len(np.unique(raw)), len(np.unique(probabilities)), int(best.sum()), bool(eligible >= training._SEATS),
    )


def _evaluate(
    samples: training._Samples, dates: tuple[date, ...], split: StudySplit, parameters: LightGBMFittingParameters,
    names: tuple[str, ...], check: Callable[[], None],
) -> dict[str, object]:
    def span(days: tuple[date, ...]) -> tuple[int, int]:
        return dates.index(days[0]), dates.index(days[-1]) + 1

    fitting = training._rank_rows(samples, *span(split.fitting))
    early = training._rank_rows(samples, *span(split.early))

    def cancelled() -> bool:
        check()
        return False

    if names == TOMORROW_FEATURE_NAMES:
        tree = training.FitTomorrowRanker(fitting, early, parameters, check, 1)
    else:
        tree = FitDailyRanker(
            fitting, early, parameters, compute_threads=1, cancel_requested=cancelled, feature_names=names,
        )
    x, y = training._observed_rows(samples, samples.rows(*span(split.calibration)))
    calibration = FitOutcomeCalibration(TomorrowTreeScores(tree, x), y, check)
    start, end = span(split.evaluation)
    section = samples.rows(start, end)
    raw = TomorrowTreeScores(tree, samples.features[section])
    probabilities = CalibratedOutcomes(raw, calibration)[:, 2]
    hits, seats, unknown, _ = training._seat_hits(probabilities, samples, start, end)
    labels = samples.labels[section]
    known = np.isfinite(labels)
    if not known.any():
        raise ValueError("tomorrow_rank_resolution_labels_missing")
    days = []
    for day in range(start, end):
        rows = samples.rows(day, day + 1)
        local = slice(rows.start - section.start, rows.stop - section.start)
        days.append(MeasureResolution(raw[local], probabilities[local], samples.boards[rows]))
    return {
        "trees": tree.num_trees(), "calibration_method": calibration.method,
        "hits": hits, "seats": seats, "unknown": unknown,
        "brier": float(np.mean((probabilities[known] - (labels[known] == 2)) ** 2)),
        "evaluated": int(known.sum()), "candidates": len(raw),
        "distinct_raw": sum(item.distinct_raw for item in days),
        "distinct_probabilities": sum(item.distinct_probabilities for item in days),
        "tied_top_days": sum(item.maximum_tied > 1 for item in days),
        "largest_top_group": max(item.maximum_tied for item in days),
        "six_equal_days": sum(item.six_equal for item in days),
    }


def CompareRankResolution(config: Path, runtime: RuntimeSettings, size: int, deadline: float) -> dict[str, object]:
    """Compare independent capacity, patience and feature changes in chronological folds."""
    def check() -> None:
        if time.monotonic() >= deadline:
            raise TimeoutError("tomorrow_rank_timeout")

    def identity() -> str:
        return StudyImplementationIdentity(__file__, ("tomorrow_rank_study.py",))

    def history() -> training.TomorrowHistoryInput:
        RequireHistoryRepackIdle(runtime.data_paths.history)
        return training.OpenTomorrowHistoryInput(runtime.data_paths.history, sqlite_policy=BuildSQLitePolicy(runtime))

    implementation = identity()
    settings = LoadTomorrowFitSettings(runtime.project_root, "v3")
    plan = LoadResearchPlan(config.parent, runtime.strategy_config_path)
    source = history()
    if not 128 <= size <= min(1024, source.universe_count):
        raise ValueError("tomorrow_rank_resolution_sample_invalid")
    calendar = source.open_dates
    splits = ResolutionSplits(calendar, plan, settings.fit_dates)
    first = calendar.index(splits[0].fitting[0])
    last = calendar.index(splits[-1].evaluation[-1])
    # One additional session settles the last label. Never fit or assess that date.
    dates = calendar[first - _PRIOR:last + 2]
    universe = (item.code for item in source.state.universe.securities)
    codes = tuple(sorted(universe, key=lambda code: sha256(code.encode()).digest())[:size])
    current = settings.ranker
    capacity = replace(current, max_depth=5, num_leaves=23)
    patience = replace(current, early_stopping_rounds=50)
    trials = (
        ("control", current, False), ("capacity", capacity, False), ("patience", patience, False),
        ("features", current, True), ("combined", replace(capacity, early_stopping_rounds=50), True),
    )
    base, expanded = _read_samples(source, codes, dates, plan, check)
    results = []
    for name, parameters, use_extra in trials:
        check()
        features = TOMORROW_FEATURE_NAMES + (_EXTRA if use_extra else ())
        folds = [
            _evaluate(expanded if use_extra else base, dates[_PRIOR:], split, parameters, features, check)
            for split in splits
        ]
        results.append({"name": name, "features": features, "parameters": asdict(parameters), "folds": folds})
    if implementation != identity():
        raise ValueError("tomorrow_rank_resolution_implementation_changed")
    if (
        source.snapshot_hash != history().snapshot_hash
        or settings != LoadTomorrowFitSettings(runtime.project_root, "v3")
        or plan != LoadResearchPlan(config.parent, runtime.strategy_config_path)
    ):
        raise ValueError("tomorrow_rank_resolution_inputs_changed")
    return {
        "scope": "development_price_only_subsample", "sample_size": size,
        "sample_hash": CanonicalResearchHash(codes), "publication": source.snapshot_hash,
        "implementation": implementation, "terminal_holdout_sessions": plan.settings.terminal_holdout_sessions,
        "splits": [
            {name: (days[0].isoformat(), days[-1].isoformat(), len(days)) for name, days in asdict(split).items()}
            for split in splits
        ],
        "trials": results,
    }
