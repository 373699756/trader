"""Compare joint training profiles or all saved formal histories when no receipt is supplied."""

from __future__ import annotations

from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass
from datetime import date
from typing import Protocol

from trader.recommendation.domain.outcomes.prediction_target import PredictionTarget, PredictionTargets
from trader.recommendation.domain.publication.models import Strategy
from trader.recommendation.domain.scoring.profile_identity import SCORING_PROFILE_IDS, ScoringProfileId
from trader.training.application.terminal_holdout_execution import ResearchCancelledError
from trader.training.domain.evaluation.baseline_downside import (
    DownsideComparison,
    DownsideDates,
    MeasureDownsideComparison,
)
from trader.training.domain.evaluation.baseline_training import BaselineModel, BaselineTraining
from trader.training.domain.evaluation.frozen_baseline import (
    BaselineDay,
    BaselineMetrics,
    BaselineObservation,
    FormalObservation,
    MeasureBaseline,
    MeasureFormalObservation,
)
from trader.training.domain.evaluation.research_identity import CanonicalResearchHash
from trader.training.domain.evaluation.seat_performance import (
    MeasureSeatPerformance,
    MeasureSeatReturnOrder,
    SeatPerformance,
    SeatReturnOrder,
)

_MAX_DATES = 366


class BaselineEvidencePort(Protocol):
    def dates(self, profile: ScoringProfileId, strategy: Strategy) -> tuple[date, ...]: ...

    def read(
        self, profile: ScoringProfileId, strategy: Strategy, target: PredictionTarget, trade_date: date,
    ) -> BaselineObservation: ...


@dataclass(frozen=True, slots=True)
class ProfileBaseline:
    profile: ScoringProfileId
    target: PredictionTarget
    model: BaselineModel | None
    observed_models: int
    excluded_dates: tuple[tuple[str, int], ...]
    observed: BaselineMetrics
    common: BaselineMetrics
    observed_performance: SeatPerformance
    common_performance: SeatPerformance
    observed_order: SeatReturnOrder
    strategy_order: SeatReturnOrder
    common_order: SeatReturnOrder
    downside: DownsideComparison
    evidence_hash: str
    observation: FormalObservation


@dataclass(frozen=True, slots=True)
class ResearchBaseline:
    training: BaselineTraining | None
    dates: tuple[date, ...]
    explicit_dates: bool
    common_dates: tuple[date, ...]
    profiles: tuple[ProfileBaseline, ...]
    gaps: tuple[str, ...]

    @property
    def complete(self) -> bool:
        return not self.gaps


@dataclass(frozen=True, slots=True)
class _ProfileObservations:
    profile: ScoringProfileId
    target: PredictionTarget
    model: BaselineModel | None
    days: tuple[BaselineDay, ...]
    excluded: tuple[tuple[str, int], ...]


def _model_conflict(day: BaselineDay, model: BaselineModel | None) -> str | None:
    quality = day.quality
    if quality is not None and (quality.trained_at > day.committed_at or quality.source_cutoff > day.trade_date):
        return "future_training_evidence"
    if model is None:
        return None
    if model.model_identity != day.model_identity:
        return "training_model_mismatch"
    if model.quality.trained_at > day.committed_at or model.quality.source_cutoff > day.trade_date:
        return "future_training_evidence"
    if quality is not None and quality != model.quality:
        return "training_quality_mismatch"
    return None


def _summarize(
    observations: _ProfileObservations, dates: tuple[date, ...], common_dates: frozenset[date], *,
    strategy_priced: frozenset[date], common_priced: frozenset[date], explicit_dates: bool,
    strategy_downside: frozenset[date], common_downside: frozenset[date],
) -> ProfileBaseline:
    days = observations.days
    common = tuple(day for day in days if day.trade_date in common_dates)
    return ProfileBaseline(
        observations.profile, observations.target, observations.model, len({day.model_identity for day in days}),
        observations.excluded, MeasureBaseline(days, dates), MeasureBaseline(common, dates, common_only=True),
        MeasureSeatPerformance(days, dates), MeasureSeatPerformance(common, dates),
        MeasureSeatReturnOrder(days, frozenset(dates)), MeasureSeatReturnOrder(days, strategy_priced),
        MeasureSeatReturnOrder(days, common_priced),
        MeasureDownsideComparison(days, dates, strategy_common=strategy_downside, all_common=common_downside),
        CanonicalResearchHash((dates, observations)),
        MeasureFormalObservation(days, observations.model, observations.excluded, explicit_dates=explicit_dates),
    )


def ExecuteResearchBaseline(
    evidence: BaselineEvidencePort, targets: PredictionTargets, training: BaselineTraining | None,
    dates: tuple[date, ...], *, cancel_requested: Callable[[], bool],
) -> ResearchBaseline:
    """Fix the calendar before reading any outcomes. Never shrink it to the best-covered profile."""
    def check() -> None:
        if cancel_requested():
            raise ResearchCancelledError("research_cancelled")

    check()
    selected_profiles = SCORING_PROFILE_IDS if training is None else training.profiles
    keys = tuple((profile, strategy) for strategy in (Strategy.TOMORROW, Strategy.D25) for profile in selected_profiles)
    explicit = bool(dates)
    if explicit:
        if len(dates) > _MAX_DATES or tuple(sorted(set(dates))) != dates:
            raise ValueError("baseline_dates_invalid")
    else:
        listed: set[date] = set()
        for profile, strategy in keys:
            check()
            listed.update(evidence.dates(profile, strategy))
        dates = tuple(sorted(listed)[-_MAX_DATES:])

    selected: list[_ProfileObservations] = []
    common = frozenset(dates)
    priced = {Strategy.TOMORROW: common, Strategy.D25: common}
    downside = {Strategy.TOMORROW: common, Strategy.D25: common}
    for profile, strategy in keys:
        target = targets.for_profile(profile, strategy)
        model = None if training is None else next(
            item for item in training.models if item.profile == profile and item.strategy is strategy
        )
        if model is not None and model.target != target:
            raise ValueError("baseline_training_target_mismatch")
        days: list[BaselineDay] = []
        reasons: Counter[str] = Counter()
        for trade_date in dates:
            check()
            observation = evidence.read(profile, strategy, target, trade_date)
            day = observation.day
            if day is None:
                assert observation.reason is not None
                reasons[observation.reason] += 1
                continue
            if day.trade_date != trade_date:
                raise ValueError("baseline_observation_date_mismatch")
            conflict = _model_conflict(day, model)
            if conflict:
                reasons[conflict] += 1
                continue
            days.append(day)
        common = common.intersection(day.trade_date for day in days if day.complete)
        priced[strategy] = priced[strategy].intersection(day.trade_date for day in days if day.six_priced)
        downside[strategy] = downside[strategy] & DownsideDates(tuple(days))
        selected.append(_ProfileObservations(profile, target, model, tuple(days), tuple(sorted(reasons.items()))))

    common_priced = priced[Strategy.TOMORROW] & priced[Strategy.D25]
    common_downside = downside[Strategy.TOMORROW] & downside[Strategy.D25]
    profiles = tuple(_summarize(
        item, dates, common, strategy_priced=priced[item.target.strategy],
        common_priced=common_priced, explicit_dates=explicit,
        strategy_downside=downside[item.target.strategy], common_downside=common_downside,
    ) for item in selected)
    gaps: list[str] = []
    if len({item.target for item in profiles}) != 2:
        gaps.append("profile_targets_differ")
    if training is None:
        gaps.append("joint_training_diagnostics_missing")
    elif any(not item.quality.coverage_complete or item.quality.brier is None for item in training.models):
        gaps.append("validation_incomplete")
    if not dates:
        gaps.append("no_evaluation_dates")
    else:
        if any(item.excluded_dates for item in profiles):
            gaps.append("formal_freezes_incomplete")
        observed = tuple(item.observed for item in profiles)
        if any(row.pending for row in observed):
            gaps.append("settlements_pending")
        if any(seat.probability is None for item in selected for day in item.days for seat in day.seats):
            gaps.append("frozen_probability_missing")
        if any(row.coverage_days < row.frozen_days or not row.model_inputs for row in observed):
            gaps.append("model_coverage_incomplete")
        # Only settled selections need a return. A confirmed suspension can settle the label without a price.
        if any(row.selected > row.pending and not row.return_count for row in observed):
            gaps.append("return_evidence_missing")
        if any(0 < row.return_count < row.selected - row.pending for row in observed):
            gaps.append("realized_returns_incomplete")
    check()
    return ResearchBaseline(training, dates, explicit, tuple(sorted(common)), profiles, tuple(gaps))
