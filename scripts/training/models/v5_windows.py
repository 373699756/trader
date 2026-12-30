"""Paired D25 V5 development diagnostics on one bounded, local residual population."""

from __future__ import annotations

import math
import time
from collections.abc import Callable
from contextlib import closing
from datetime import date
from pathlib import Path
from typing import Literal

import numpy as np

from scripts.training.jobs.training_source_guard import ReadOnlyTrainingSource
from scripts.training.samples.v5_samples import V5_SAMPLE_LAYOUT
from trader.download.domain.current_industry import CurrentIndustrySnapshot
from trader.download.domain.history_control import HistorySnapshot
from trader.download.infra.history_snapshot_reader import HistorySnapshotReader
from trader.infra.serialization.canonical_codec import CanonicalDigest
from trader.infra.sqlite_policy import SQLiteIoPolicy
from trader.recommendation.domain.publication.models import Strategy
from trader.recommendation.infra.settings.loading import LoadPredictionTargets
from trader.training.application.resources import TrainingSampleSettings
from trader.training.application.tomorrow_training import ProductionTrainingWindow
from trader.training.domain.profile_training import BuildProfileDiagnosticPlan
from trader.training.domain.sample_coverage import TrainingSplitName
from trader.training.infra.d25.calibration import (
    AssessD25Probabilities,
    CalibrateD25Outcomes,
    CalibratedD25Probabilities,
    HasD25ProbabilityLabels,
)
from trader.training.infra.d25.contracts import StandardD25Profile
from trader.training.infra.d25.v5.contracts import V5_D25_HEAD
from trader.training.infra.d25.v5.probability import FitD25Tcn
from trader.training.infra.history.aligned_training_rows import AlignmentReadDates, AlignTrainingRows
from trader.training.infra.history.history_training_input import SQLiteHistoryTrainingInputSnapshot
from trader.training.infra.research_settings import LoadResearchSettings
from trader.training.infra.sample_builder import BuildTrainingSamples, TrainingSampleBuildRequest
from trader.training.infra.probability_calibration import CalibratedOutcomes
from trader.training.infra.sample_index import SQLiteTrainingSampleIndex, TrainingSampleBatch, TrainingSampleMatrix
from trader.training.infra.sample_schema import TrainingFeatureNames
from trader.training.infra.tcn.network import ConfigureTcnRuntime
from trader.training.infra.tcn.settings import TcnFittingParameters
from trader.training.infra.training_settings import LoadD25TrainingSettings

_Inputs = Literal["full", "auxiliary_only", "sequence_only"]


def _batch(index: SQLiteTrainingSampleIndex, industry: str, split: TrainingSplitName) -> TrainingSampleBatch:
    parts = list(index.iter_batches(industry, V5_D25_HEAD, split))
    if not parts:
        raise ValueError("v5_comparison_empty_split")
    return TrainingSampleBatch(
        np.concatenate([part.features for part in parts]), np.concatenate([part.labels for part in parts]),
        tuple(day for part in parts for day in part.trade_dates),
        tuple(code for part in parts for code in part.codes),
        tuple(group for part in parts for group in part.industries),
    )


def _features(matrix: np.ndarray, inputs: _Inputs) -> np.ndarray:
    # FitD25Tcn consumes its input. Never normalize or mask the shared matrix in place.
    result: np.ndarray = matrix.copy(order="C")
    if inputs == "auxiliary_only":
        result[:, V5_SAMPLE_LAYOUT.auxiliary:] = 0
    elif inputs == "sequence_only":
        result[:, :V5_SAMPLE_LAYOUT.auxiliary] = 0
    return result


def _prior_shift(training_rate: float, calibration_rate: float) -> float:
    """Diagnostic intercept offset fixed before scoring, independent of validation labels."""
    if not 0 < training_rate < 1 or not 0 < calibration_rate < 1:
        raise ValueError("v5_comparison_prior_requires_both_classes")
    return math.log(training_rate / (1 - training_rate)) - math.log(calibration_rate / (1 - calibration_rate))


def _compare(
    training: TrainingSampleBatch, calibration: TrainingSampleBatch, validation: TrainingSampleBatch,
    dates: tuple[date, ...], inputs: _Inputs, options: TcnFittingParameters, check: Callable[[], None],
) -> dict[str, object]:
    allowed = frozenset(dates)
    rows = np.array([day in allowed for day in training.trade_dates])
    labels = training.labels[rows]
    if len(labels) < options.minimum_industry_training_rows or not HasD25ProbabilityLabels(labels):
        raise ValueError("v5_comparison_insufficient_training")
    ConfigureTcnRuntime(training=True, compute_threads=options.compute_threads)
    matrix = TrainingSampleMatrix(_features(training.features[rows], inputs), labels)
    _, logits = FitD25Tcn(matrix, options, options.compute_threads, check)
    ConfigureTcnRuntime(training=False)
    fitted = CalibrateD25Outcomes(logits(_features(calibration.features, inputs)), calibration.labels, check)
    intercept, slope = fitted.weights
    shift = _prior_shift(float(np.mean(labels == 2)), float(np.mean(calibration.labels == 2)))
    scores = logits(_features(validation.features, inputs))
    days = tuple(sorted(set(validation.trade_dates)))
    assessment = AssessD25Probabilities(
        scores, validation.labels, fitted, validation_dates=days, scored_dates=set(days),
        sample_rows=len(scores), labeled_rows=len(scores), training_rows=len(labels), training_positive_rows=int(np.count_nonzero(labels == 2)),
    )
    probabilities = CalibratedOutcomes(scores, fitted)[:, 2]
    hit_scores = scores[:, 2] - np.logaddexp(scores[:, 0], scores[:, 1])
    diagnostic = CalibratedD25Probabilities(hit_scores, (intercept + shift, slope))
    hits = 0
    for day in days:
        indices = [i for i, observed in enumerate(validation.trade_dates) if observed == day]
        if len(indices) < 6:
            raise ValueError("v5_comparison_daily_coverage")
        indices.sort(key=lambda i: (-probabilities[i], validation.codes[i]))
        hits += int(np.count_nonzero(validation.labels[indices[:6]] == 2))
    return {
        "inputs": inputs, "fit_sessions": len(dates), "fit_start": dates[0].isoformat(),
        "training_rows": len(labels), "training_rate": float(np.mean(labels == 2)),
        "brier": assessment.brier, "baseline_brier": assessment.baseline_brier,
        "calibration_method": fitted.method, "calibration_slope": slope,
        "training_prior_shift_brier": float(np.mean(np.square(diagnostic - (validation.labels == 2)))),
        "mean_probability": float(probabilities.mean()), "daily_top_six_hits": hits,
        "daily_top_six_total": 6 * len(days),
    }


def CompareV5Windows(
    source: Path, work: Path, *, project: Path, strategy_path: Path, sample_settings: TrainingSampleSettings,
    sqlite_policy: SQLiteIoPolicy, industry_snapshot: CurrentIndustrySnapshot, industry: str,
    codes: tuple[str, ...], expected_snapshot: HistorySnapshot,
) -> dict[str, object]:
    """Use nested fitting dates, shared mature validation, and no model publication."""
    started = time.monotonic()

    def check() -> None:
        if time.monotonic() - started >= 1800:
            raise TimeoutError("v5_window_comparison_timeout")

    settings = LoadD25TrainingSettings(project, "v5")
    options = settings.fitting
    registered = LoadResearchSettings(strategy_path.parent).candidates_for("v5")
    candidates = tuple(sorted({settings.fit_dates, *registered}))
    if not isinstance(options, TcnFittingParameters) or len(codes) > 128:
        raise ValueError("v5_comparison_settings_invalid")
    profile = StandardD25Profile("v5")
    target = LoadPredictionTargets(strategy_path).for_profile("v5", Strategy.D25)
    work.mkdir(parents=True, exist_ok=False)
    with ReadOnlyTrainingSource(source):
        history = SQLiteHistoryTrainingInputSnapshot.open(
            source, industry_snapshot=industry_snapshot, sqlite_policy=sqlite_policy,
        )
        if history.published_snapshot != expected_snapshot:
            raise ValueError("v5_comparison_source_changed")
        snapshot = history.snapshot
        calendar = snapshot.calendar.open_dates
        plan = BuildProfileDiagnosticPlan(
            calendar, source_cutoff=snapshot.source_cutoff, fit_sessions=max(candidates),
            history_sessions=profile.history_sessions, algorithm="tcn",
        )
        window = ProductionTrainingWindow(plan, tuple(day for day in calendar if day <= snapshot.source_cutoff))
        dates = tuple(sorted(AlignmentReadDates(calendar, window.readable_dates)))
        intervals = tuple(item for item in snapshot.listing_intervals if item[0] in codes)
        reader = HistorySnapshotReader(source, sqlite_policy=sqlite_policy)
        with SQLiteTrainingSampleIndex(
            work / "samples.sqlite3", TrainingFeatureNames(profile.heads), sample_settings=sample_settings,
            sequence_layout=V5_SAMPLE_LAYOUT, sqlite_policy=sqlite_policy,
        ) as index:
            with (
                closing(reader.iter_training_rows(
                    expected_snapshot, dates, codes, lambda _: check(), industry_snapshot=industry_snapshot,
                )) as physical,
                closing(AlignTrainingRows(physical, dates, intervals, start=min(window.readable_dates))) as aligned,
            ):
                BuildTrainingSamples(
                    TrainingSampleBuildRequest(history, codes, window, index, profile, d25_target=target),
                    aligned_rows=aligned, aligned_dates=frozenset(dates),
                )
            training = _batch(index, industry, "training")
            calibration = _batch(index, industry, "calibration")
            validation = _batch(index, industry, "validation")
        for batch, expected in (
            (training, plan.fitting_dates), (calibration, plan.calibration_dates), (validation, plan.validation_dates),
        ):
            if set(batch.trade_dates) != set(expected):
                raise ValueError("v5_comparison_incomplete_dates")
        arms: list[tuple[int, _Inputs]] = [(count, "full") for count in candidates]
        arms.extend([(settings.fit_dates, "auxiliary_only"), (settings.fit_dates, "sequence_only")])
        results = [
            _compare(training, calibration, validation, plan.fitting_dates[-count:], inputs, options, check)
            for count, inputs in arms
        ]
        after = SQLiteHistoryTrainingInputSnapshot.open(
            source, industry_snapshot=industry_snapshot, sqlite_policy=sqlite_policy,
        )
        if after.published_snapshot != expected_snapshot:
            raise ValueError("v5_comparison_source_changed")
    return {
        "status": "passed",
        "summary": {
            "input_scope": "bounded_local_industry_residuals", "production_authority": False,
            "terminal_holdout_opened": False, "source_identity_unchanged": True,
            "input_hash": snapshot.training_input_hash, "code_hash": CanonicalDigest(codes),
            "plan_hash": plan.content_hash, "industry": industry, "code_count": len(codes), "seed": options.seed,
            "quality_accepted": False, "parameters_hash": CanonicalDigest(options),
            "source_cutoff": snapshot.source_cutoff.isoformat(), "epochs": options.epochs,
            "calibration_rows": len(calibration.labels), "calibration_rate": float(np.mean(calibration.labels == 2)),
            "validation_rows": len(validation.labels), "validation_rate": float(np.mean(validation.labels == 2)),
            "validation_start": plan.validation_dates[0].isoformat(), "validation_end": plan.validation_dates[-1].isoformat(),
            "comparisons": results, "seconds": round(time.monotonic() - started, 3),
        },
    }
