"""In-memory V5 research with independent probabilities and optional matched controls."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import date
from itertools import groupby

from trader.recommendation.domain.outcomes.prediction_target import PredictionTarget
from trader.recommendation.domain.publication.models import Strategy
from trader.training.domain.evaluation.research_plan import ResearchExecutionPlan
from trader.training.domain.evaluation.return_study import (
    RankReturnSignals,
    ReturnRanking,
    ReturnSignal,
    ReturnSnapshot,
)
from trader.training.domain.evaluation.sequence_plan import SequenceReturnSettings
from trader.training.domain.evaluation.study_local import LOCAL_FACTORS
from trader.training.domain.evaluation.study_schedule import SequenceStudySplits, StudySplit
from trader.training.domain.probability_calibration import ProbabilityCalibration
from trader.training.infra.memory_admission import TrainingMemoryBudget
from trader.training.infra.research.sequence_returns import (
    RunSequenceReturns,
    SequenceReturnPrediction,
    SequenceSampleBytes,
)
from trader.training.infra.research.study_algorithms import Check, StudyAlgorithmUnavailableError


@dataclass(frozen=True, slots=True)
class SequenceRankings:
    matched_original: ReturnRanking | None
    matched_local: ReturnRanking | None
    static: ReturnRanking
    lstm: ReturnRanking
    local_static: ReturnRanking | None
    local_lstm: ReturnRanking | None


@dataclass(frozen=True, slots=True)
class SequenceDayResult:
    trade_date: date
    roster: tuple[str, ...]
    predictions: tuple[SequenceReturnPrediction, ...]
    rankings: SequenceRankings


@dataclass(frozen=True, slots=True)
class SequenceStudy:
    target: PredictionTarget
    settings: SequenceReturnSettings
    extra_factors: tuple[str, ...]
    split: StudySplit
    days: tuple[SequenceDayResult, ...]
    calibration: ProbabilityCalibration
    hit_rows: int
    return_rows: int


def _rankings(
    day: date, predictions: tuple[SequenceReturnPrediction, ...], with_local: bool,
) -> SequenceRankings:
    """Keep the full candidate pool even when an original control is incomplete."""
    controls = []
    local = []
    for row in predictions:
        reference = row.reference
        if reference is None:
            continue
        original = ReturnSignal(
            row.code, row.board, reference.probabilities.target_probability,
            reference.order_value, row.action, reference=reference,
        )
        controls.append(original)
        if reference.local_score is not None:
            local.append(replace(original, order_value=reference.local_score))

    def rank(value: Callable[[SequenceReturnPrediction], float | None]) -> ReturnRanking:
        signals = []
        for prediction in predictions:
            score = value(prediction)
            if score is None:
                raise StudyAlgorithmUnavailableError("sequence_return_unpaired")
            signals.append(ReturnSignal(
                prediction.code,
                prediction.board,
                prediction.probability,
                score,
                prediction.action,
                predicted_return_pct=score,
                reference=prediction.reference,
            ))
        return RankReturnSignals(day, tuple(signals))

    return SequenceRankings(
        RankReturnSignals(day, tuple(controls)) if len(controls) == len(predictions) else None,
        RankReturnSignals(day, tuple(local)) if len(local) == len(predictions) else None,
        rank(lambda row: row.static_return_pct),
        rank(lambda row: row.lstm_return_pct),
        rank(lambda row: row.local_static_return_pct) if with_local else None,
        rank(lambda row: row.local_lstm_return_pct) if with_local else None,
    )


def SequenceWorkspaceBytes(universe: int, split: StudySplit, settings: SequenceReturnSettings) -> int:
    """Estimate a single strategy, with any local factors already appended to settings."""
    if type(universe) is not int or universe < 1:
        raise ValueError("sequence_study_input_invalid")
    width, steps, hidden = len(settings.factors), settings.steps, settings.hidden_size
    # Reserve each store's leading window and 25% scratch. Both fitting stores are released
    # before calibration, whose samples in turn are released before the first evaluation.
    fitting = (
        SequenceSampleBytes(universe, len(split.fitting), settings)
        + SequenceSampleBytes(universe, len(split.early), settings)
    ) * 5 // 4
    calibration = SequenceSampleBytes(universe, len(split.calibration), settings) * 5 // 4
    calibration += universe * len(split.calibration) * 128
    rankings = universe * len(split.evaluation) * 2048
    # Keep the rolling history, signal and future label bars throughout all phases.
    history = universe * ((settings.prior_sessions + 8) * 864 + steps * 40 + 4096)
    # Include temporary float64/float32 copies, recurrent gates, gradients and Adam state.
    batch = settings.batch_size * steps * (width * 40 + hidden * 128)
    models = (width + hidden + 2) * hidden * 4 * 64
    return max(fitting, calibration, rankings) + history + batch + models + 192 * 1024**2


def RunSequenceStudy(
    strategy: Strategy, *, plan: ResearchExecutionPlan, calendar: tuple[date, ...],
    evaluation: tuple[date, ...], universe_size: int, snapshot: Callable[[date], ReturnSnapshot],
    budget: TrainingMemoryBudget, check: Check,
) -> SequenceStudy:
    """Compare static and recurrent predictions on identical, completed inputs. No outcome reader."""
    if type(universe_size) is not int or universe_size < 1 or not evaluation:
        raise ValueError("sequence_study_input_invalid")
    target = plan.prediction_targets.for_profile("v5", strategy)
    settings = plan.settings.sequence_study
    extra = tuple(name for name in LOCAL_FACTORS if name not in settings.factors) if settings.compare_local else ()
    splits = SequenceStudySplits(strategy, calendar, evaluation, plan, extra_factors=extra)
    if not splits:
        raise StudyAlgorithmUnavailableError("sequence_study_dates_insufficient")
    split, = splits
    combined = replace(settings, factors=settings.factors + extra)
    with budget.reserve(SequenceWorkspaceBytes(universe_size, split, combined), check):
        forecast = RunSequenceReturns(
            target, calendar, split, snapshot, settings, check,
            universe_size=universe_size, extra_factors=extra,
        )
        days = []
        by_day = groupby(forecast.predictions, key=lambda row: row.trade_date)
        for (day, rows), roster in zip(by_day, forecast.rosters, strict=True):
            check()
            observations = tuple(rows)
            days.append(SequenceDayResult(day, roster, observations, _rankings(day, observations, bool(extra))))
        if tuple(item.trade_date for item in days) != evaluation:
            raise StudyAlgorithmUnavailableError("sequence_evaluation_dates_incomplete")
    return SequenceStudy(
        target,
        settings,
        extra,
        split,
        tuple(days),
        forecast.calibration,
        forecast.hit_rows,
        forecast.return_rows,
    )
