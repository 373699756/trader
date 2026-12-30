"""Paired, price-only Tomorrow V3 diagnostics on a fixed development sub-universe."""

from __future__ import annotations

import time
from collections.abc import Callable
from contextlib import closing
from dataclasses import asdict, dataclass, replace
from datetime import date
from hashlib import sha256
from pathlib import Path

import numpy as np

from scripts.training.models.study_implementation import StudyImplementationIdentity
from trader.bootstrap import BuildSQLitePolicy
from trader.download.infra.history_partition_repack import RequireHistoryRepackIdle
from trader.infra.settings import RuntimeSettings
from trader.recommendation.domain.market.tomorrow_probability import TOMORROW_FEATURE_NAMES
from trader.recommendation.domain.market.v3.tomorrow_features import V3_PRIOR_SESSIONS, V3_SIGNAL_NAMES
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
    if (
        not splits or len(evaluation) != settings.evaluation_sessions
        or calendar.index(splits[0].fitting[0]) < V3_PRIOR_SESSIONS
    ):
        raise ValueError("tomorrow_rank_resolution_history_insufficient")
    return splits


def _read_samples(
    source: training.TomorrowHistoryInput, codes: tuple[str, ...], dates: tuple[date, ...],
    plan: ResearchExecutionPlan, check: Callable[[], None],
) -> tuple[training._Samples, training._Samples]:
    cap = (len(dates) - V3_PRIOR_SESSIONS - 1) * len(codes)
    target = plan.prediction_targets.for_profile("v3", Strategy.TOMORROW)
    with closing(source.reader.iter_training_rows(
        source.state.snapshot, dates, codes, industry_snapshot=None,
    )) as rows:
        expanded = training._collect_samples(rows, dates, cap, check, target, rank_prior=V3_PRIOR_SESSIONS)
    if any(a == b for a, b in zip(expanded.offsets[:-1], expanded.offsets[1:], strict=True)):
        raise ValueError("tomorrow_rank_resolution_empty_day")
    assert isinstance(expanded.features, np.ndarray)
    return replace(expanded, features=expanded.features[:, :len(TOMORROW_FEATURE_NAMES)]), expanded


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

    if names == TOMORROW_FEATURE_NAMES + V3_SIGNAL_NAMES:
        tree = training.FitTomorrowRanker(fitting, early, parameters, check, 1)
    else:
        tree = FitDailyRanker(
            fitting, early, parameters, compute_threads=1, cancel_requested=cancelled, feature_names=names,
        )
    x, y = training._observed_rows(samples, samples.rows(*span(split.calibration)))
    assert isinstance(x, np.ndarray)
    calibration = FitOutcomeCalibration(TomorrowTreeScores(tree, x), y, check)
    start, end = span(split.evaluation)
    section = samples.rows(start, end)
    assert isinstance(samples.features, np.ndarray)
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
    dates = calendar[first - V3_PRIOR_SESSIONS:last + 2]
    universe = (item.code for item in source.state.universe.securities)
    codes = tuple(sorted(universe, key=lambda code: sha256(code.encode()).digest())[:size])
    # Keep the six-column study reference fixed as the deployed model changes.
    current = settings.ranker
    reference = replace(current, max_depth=3, num_leaves=7, early_stopping_rounds=20)
    capacity = replace(reference, max_depth=current.max_depth, num_leaves=current.num_leaves)
    patience = replace(reference, early_stopping_rounds=current.early_stopping_rounds)
    trials = (
        ("control", reference, False), ("capacity", capacity, False), ("patience", patience, False),
        ("features", reference, True), ("combined", current, True),
    )
    base, expanded = _read_samples(source, codes, dates, plan, check)
    results = []
    for name, parameters, use_extra in trials:
        check()
        features = TOMORROW_FEATURE_NAMES + (V3_SIGNAL_NAMES if use_extra else ())
        folds = [
            _evaluate(expanded if use_extra else base, dates[V3_PRIOR_SESSIONS:], split, parameters, features, check)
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
