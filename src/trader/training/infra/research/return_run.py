"""Bounded, in-memory comparison of daily candidates. No publication or outcome reader."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import date
from math import isfinite

from trader.recommendation.domain.publication.models import RecommendationAction, Strategy
from trader.recommendation.domain.scoring.profile_identity import ScoringProfileId
from trader.training.domain.evaluation.research_plan import ResearchExecutionPlan
from trader.training.domain.evaluation.return_study import (
    DailyReturnCandidate,
    RankReturnSignals,
    ReturnCandidate,
    ReturnQuotePolicy,
    ReturnRanking,
    ReturnSignal,
    ReturnSnapshot,
)
from trader.training.domain.evaluation.study_schedule import RollingStudySplits, StudySplit, StudyWorkspaceBytes
from trader.training.infra.memory_admission import TrainingMemoryBudget
from trader.training.infra.research.return_inputs import PrepareReturnFold, ReturnCoverage, ReturnFold
from trader.training.infra.research.return_models import FitReturnModels, ReturnScores
from trader.training.infra.research.study_algorithms import Check, StudyAlgorithmUnavailableError
from trader.training.infra.research.study_calibration import StudyCalibration
from trader.training.infra.research.study_scoring import StudyFittingSettings


@dataclass(frozen=True, slots=True)
class ReturnDayResult:
    candidate: ReturnRanking
    matched_original: ReturnRanking | None
    matched_local: ReturnRanking | None
    matched_local_proxy: ReturnRanking | None


@dataclass(frozen=True, slots=True)
class ReturnTrial:
    model: str
    factors: tuple[str, ...]
    scope: str
    hit_rows: int
    return_rows: int
    calibration: StudyCalibration
    days: tuple[ReturnDayResult, ...]
    grouping_issue: str | None


@dataclass(frozen=True, slots=True)
class ReturnStudy:
    candidate: ReturnCandidate
    split: StudySplit
    coverage: tuple[ReturnCoverage, ...]
    trials: tuple[ReturnTrial, ...]


def _trial(fold: ReturnFold, scores: ReturnScores, check: Check) -> ReturnTrial:
    days = []
    for day, coverage in zip(fold.inputs.evaluation, fold.coverage, strict=True):
        check()
        predicted: list[ReturnSignal] = []
        original: list[ReturnSignal] = []
        local: list[ReturnSignal] = []
        proxy: list[ReturnSignal] = []
        actions = dict(coverage.actions)
        references = {ref.code: ref for ref in coverage.references}
        for (code, board, _), position in zip(day.population, day.positions, strict=True):
            if position is None:
                continue
            index, local_score = position
            probability = float(scores.probabilities[index])
            if not isfinite(probability):
                continue
            value = float(scores.order_values[index])
            reference = references.get(code)
            action = actions.get(code, RecommendationAction.UNAVAILABLE)
            forecast = ReturnSignal(
                code, board, probability, value, action,
                None if scores.model == "lambdarank_graded" else value, reference,
            )
            predicted.append(forecast)
            if local_score is not None:
                proxy.append(replace(forecast, order_value=local_score, predicted_return_pct=None))
            if reference is not None:
                control = ReturnSignal(
                    code, board, reference.probabilities.target_probability, reference.order_value,
                    action, reference=reference,
                )
                original.append(control)
                if reference.local_score is not None:
                    local.append(replace(control, order_value=reference.local_score))

        days.append(ReturnDayResult(
            RankReturnSignals(day.trade_date, tuple(predicted)),
            _matched(day.trade_date, original, len(predicted)),
            _matched(day.trade_date, local, len(predicted)),
            _matched(day.trade_date, proxy, len(predicted)),
        ))
    return ReturnTrial(
        scores.model, scores.factors, scores.scope, scores.hit_rows, scores.return_rows,
        scores.calibration, tuple(days), scores.grouping_issue,
    )


def _matched(day: date, rows: list[ReturnSignal], count: int) -> ReturnRanking | None:
    if not rows or len(rows) != count:
        return None
    return RankReturnSignals(day, tuple(rows))


def ReturnWorkspaceBytes(
    universe_size: int, days: int, candidate: ReturnCandidate, plan: ResearchExecutionPlan,
) -> int:
    """Bound retained candidate signals and paired controls in addition to training matrices."""
    grouped = candidate.profile == "v2" and candidate.target.strategy is Strategy.D25
    arms = 2 if candidate.profile == "v1" else 8 if grouped else 4
    required = StudyWorkspaceBytes(universe_size, days, candidate, settings=plan.settings)
    return required + universe_size * days * arms * 1024


def RunReturnStudy(
    profile: ScoringProfileId, strategy: Strategy, *, plan: ResearchExecutionPlan, settings: StudyFittingSettings,
    calendar: tuple[date, ...], evaluation: tuple[date, ...], universe_size: int,
    snapshot: Callable[[date], ReturnSnapshot], budget: TrainingMemoryBudget, check: Check,
    quote_policy: ReturnQuotePolicy | None = None,
) -> ReturnStudy:
    """Require a registered development split before requesting any point-in-time input."""
    if (
        settings.research != plan.settings or settings.v3_targets != plan.prediction_targets.v3
        or type(universe_size) is not int or universe_size <= 0 or not evaluation
    ):
        raise ValueError("return_study_settings_invalid")
    candidate = DailyReturnCandidate(plan, profile, strategy)
    splits = RollingStudySplits(candidate, calendar, evaluation, 1, plan)
    if not splits:
        raise StudyAlgorithmUnavailableError("return_study_dates_insufficient")
    split, = splits
    required = ReturnWorkspaceBytes(universe_size, len(evaluation), candidate, plan)
    with budget.reserve(required, check):
        fold = PrepareReturnFold(candidate, calendar, split, snapshot, universe_size, check, quote_policy=quote_policy)
        results = FitReturnModels(candidate, fold.inputs, settings, check)
        trials = tuple(_trial(fold, scores, check) for scores in results)
    return ReturnStudy(candidate, split, fold.coverage, trials)
