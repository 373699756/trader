"""Group C formal decisions, maturity and comparable fixed-seat observations."""

from __future__ import annotations

import math
from collections import Counter
from dataclasses import dataclass
from datetime import date, datetime
from statistics import fmean
from typing import Literal

from trader.recommendation.domain.market.models import Board
from trader.recommendation.domain.outcomes.target_outcome import TargetOutcome
from trader.recommendation.domain.publication.historical_pipeline import (
    HistoricalPipelineStage,
    HistoricalSourceState,
    HistoricalStageSnapshot,
    HistoricalStageState,
)
from trader.recommendation.domain.publication.models import RecommendationAction, Strategy
from trader.training.domain.evaluation.baseline_training import BaselineModel
from trader.training.domain.evaluation.pipeline_losses import MeasurePipelineLosses, PipelineLosses
from trader.training.domain.evaluation.probability_errors import MeasureProbabilityErrors, ProbabilityErrors
from trader.training.domain.model_quality import ModelQuality

BASELINE_SEATS = 6


@dataclass(frozen=True, slots=True)
class BaselineSeat:
    probability: float | None
    outcome: TargetOutcome
    actual_return_pct: float | None
    board: Board | None = None
    code: str | None = None
    d25_returns_pct: tuple[float, float, float, float] | None = None
    action: RecommendationAction | None = None
    veto_origins: tuple[Literal["local", "deepseek"], ...] = ()
    veto_without_origin: bool = False
    downside_status: Literal["pass", "observe"] | None = None

    def __post_init__(self) -> None:
        if self.downside_status not in (None, "pass", "observe"):
            raise ValueError("baseline_downside_status_invalid")
        if (
            (self.probability is not None and (
                type(self.probability) not in (int, float) or not 0 <= self.probability <= 1
            ))
            or not isinstance(self.outcome, TargetOutcome)
        ):
            raise ValueError("baseline_seat_probability_or_outcome_invalid")
        realized = self.actual_return_pct
        if realized is not None and (
            type(realized) not in (int, float) or not math.isfinite(realized)
            or realized < -100 or self.outcome is TargetOutcome.PENDING
        ):
            raise ValueError("baseline_seat_return_invalid")
        periods = self.d25_returns_pct
        if periods is not None and (
            realized is None or len(periods) != 4
            or any(type(value) not in (int, float) or not math.isfinite(value) or value < -100 for value in periods)
            or not math.isclose(fmean(periods), realized, abs_tol=1e-9)
        ):
            raise ValueError("baseline_seat_period_returns_invalid")


@dataclass(frozen=True, slots=True)
class BaselineDay:
    trade_date: date
    model_identity: str
    record_version: str
    seats: tuple[BaselineSeat, ...]
    model_inputs: int | None
    model_outputs: int | None
    quality: ModelQuality | None
    committed_at: datetime
    payload_hash: str
    stage_snapshots: tuple[HistoricalStageSnapshot, ...] = ()

    def __post_init__(self) -> None:
        if (
            len(self.seats) > BASELINE_SEATS or not self.record_version
            or self.committed_at.utcoffset() is None or self.committed_at.date() != self.trade_date
            or any(len(key) != 64 or any(c not in "0123456789abcdef" for c in key)
                   for key in (self.model_identity, self.payload_hash))
        ):
            raise ValueError("baseline_freeze_identity_invalid")
        if self.model_inputs is None and self.model_outputs is None:
            return
        if (
            type(self.model_inputs) is not int or type(self.model_outputs) is not int
            or not len(self.seats) <= self.model_outputs <= self.model_inputs
        ):
            raise ValueError("baseline_model_counts_invalid")

    @property
    def complete(self) -> bool:
        return all(seat.outcome is not TargetOutcome.PENDING for seat in self.seats)

    @property
    def six_priced(self) -> bool:
        return len(self.seats) == BASELINE_SEATS and all(seat.actual_return_pct is not None for seat in self.seats)


@dataclass(frozen=True, slots=True)
class BaselineObservation:
    day: BaselineDay | None
    reason: str | None

    def __post_init__(self) -> None:
        if (self.day is None) != bool(self.reason):
            raise ValueError("baseline_observation_requires_evidence_or_reason")


@dataclass(frozen=True, slots=True)
class FormalObservationDay:
    """A post-training production freeze, including days with incomplete inputs or outcomes."""

    trade_date: date
    model_age_seconds: float
    inputs: int | None
    outputs: int | None
    selected: int
    pending: int
    known_hits: int
    priced: int
    mean_return_pct: float | None
    vetoes: int
    pipeline_state: str
    maximum_source_age_seconds: float | None
    slowest_stage_ms: int | None
    gaps: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class FormalObservation:
    days: tuple[FormalObservationDay, ...]
    excluded: tuple[tuple[str, int], ...]
    gaps: tuple[str, ...]
    adoption_blockers: tuple[str, ...]


def _observe_day(day: BaselineDay, model: BaselineModel) -> FormalObservationDay:
    seats = day.seats
    pending = sum(item.outcome is TargetOutcome.PENDING for item in seats)
    returns = tuple(item.actual_return_pct for item in seats if item.actual_return_pct is not None)
    gaps: list[str] = []
    if pending:
        gaps.append("settlements_pending")
    if any(seat.probability is None for seat in seats):
        gaps.append("frozen_probability_missing")
    if len(returns) < len(seats) - pending:
        gaps.append("realized_returns_incomplete")
    if model.strategy is Strategy.D25 and any(
        seat.d25_returns_pct is None and seat.outcome is not TargetOutcome.PENDING for seat in seats
    ):
        gaps.append("d25_period_returns_incomplete")
    if day.quality is None:
        gaps.append("frozen_quality_missing")
    # Stage counts measure the model filter only. They cannot certify the
    # separate eligible-universe, per-board or executable-return requirements.
    stages = day.stage_snapshots
    valid = MeasurePipelineLosses((stages,)).evidence_days == 1
    state = "unknown"
    if valid:
        model_stage = next(item for item in stages if item.stage is HistoricalPipelineStage.MODEL_FILTER)
        if (day.model_inputs, day.model_outputs) != (model_stage.input_count, model_stage.output_count):
            raise ValueError("baseline_model_stage_counts_mismatch")
        if any(
            stage.failed_count or stage.state in (HistoricalStageState.FAILED, HistoricalStageState.NOT_READY)
            or stage.source_health.state is HistoricalSourceState.UNAVAILABLE for stage in stages
        ):
            state = "failed"
        elif any(stage.degraded or stage.source_health.state is HistoricalSourceState.DEGRADED for stage in stages):
            state = "degraded"
        else:
            state = "ready"
    if state != "ready":
        gaps.append(f"pipeline_{state}")
    inputs, outputs = (day.model_inputs, day.model_outputs) if valid else (None, None)
    if not inputs or outputs is None:
        gaps.append("model_filter_coverage_unknown")
    elif outputs * 100 < inputs * 95:
        gaps.append("model_filter_coverage_below_95pct")
    ages = tuple(stage.source_health.age_seconds for stage in stages if stage.source_health.age_seconds is not None)
    latencies = tuple(stage.latency_ms for stage in stages if stage.latency_ms is not None)
    return FormalObservationDay(
        day.trade_date,
        (day.committed_at - model.quality.trained_at).total_seconds(),
        inputs,
        outputs,
        len(seats),
        pending,
        sum(item.outcome is TargetOutcome.HIT for item in seats),
        len(returns),
        fmean(returns) if returns and len(returns) == len(seats) else None,
        sum(bool(item.veto_origins) or item.veto_without_origin for item in seats),
        state,
        max(ages) if valid and len(ages) == len(stages) else None,
        max(latencies) if valid and len(latencies) == len(stages) else None,
        tuple(gaps),
    )


def MeasureFormalObservation(
    days: tuple[BaselineDay, ...],
    model: BaselineModel | None,
    excluded: tuple[tuple[str, int], ...],
    *,
    explicit_dates: bool,
) -> FormalObservation:
    """Summarize bound freezes without treating a retrospective date list as preregistration."""
    reasons = Counter(dict(excluded))
    observed: list[FormalObservationDay] = []
    gaps: list[str] = []
    if not explicit_dates:
        gaps.append("observation_dates_not_explicit")
    if model is None:
        gaps.append("joint_training_diagnostics_missing")
        if days:
            reasons["training_model_unbound"] += len(days)
    else:
        quality = model.quality
        if not quality.coverage_complete or quality.brier is None or quality.baseline_brier is None:
            gaps.append("training_validation_incomplete")
        for day in days:
            if day.model_identity != model.model_identity or day.quality is not None and day.quality != quality:
                raise ValueError("baseline_observation_model_mismatch")
            if day.trade_date <= quality.trained_at.date() or day.committed_at <= quality.trained_at:
                reasons["freeze_not_after_training_date"] += 1
                continue
            observed.append(_observe_day(day, model))
    if reasons:
        gaps.append("requested_formal_dates_incomplete")
    if not observed:
        gaps.append("no_post_training_formal_freezes")
    elif not any(day.selected for day in observed):
        gaps.append("no_selected_seats")
    gaps.extend(sorted({gap for day in observed for gap in day.gaps}))
    blockers = list(gaps)
    if model is not None:
        calibration = model.quality.diagnostic_calibration or model.quality.calibration
        if calibration.constant_scores or calibration.raw_slope is None or calibration.raw_slope <= 0:
            blockers.append("calibration_stability_not_proven")
        if (
            model.quality.brier is not None and model.quality.baseline_brier is not None
            and model.quality.brier >= model.quality.baseline_brier
        ):
            blockers.append("brier_improvement_not_proven")
    blockers.extend((
        "historical_return_validation_unverified",
        "terminal_holdout_pass_unverified",
        "forward_preregistration_and_stop_rules_unverified",
        "universe_and_board_coverage_unverified",
        "execution_costs_and_risk_unverified",
        "hdd_performance_acceptance_unverified",
        "rollback_package_unverified",
        "manual_production_authorization_required",
    ))
    return FormalObservation(tuple(observed), tuple(sorted(reasons.items())), tuple(gaps), tuple(blockers))


@dataclass(frozen=True, slots=True)
class SeatHitForecast:
    """Compare the frozen probabilities with outcomes on exactly the same settled seats."""

    rows: int
    expected_hits: float | None
    actual_hits: int | None

    @property
    def expected_minus_actual(self) -> float | None:
        if self.expected_hits is None or self.actual_hits is None:
            return None
        return self.expected_hits - self.actual_hits


def _calibration_pairs(seats: tuple[BaselineSeat, ...]) -> tuple[tuple[float, float], ...]:
    return tuple(
        (seat.probability, float(seat.outcome is TargetOutcome.HIT))
        for seat in seats if seat.probability is not None and seat.outcome is not TargetOutcome.PENDING
    )


def _hit_forecast(pairs: tuple[tuple[float, float], ...]) -> SeatHitForecast:
    if not pairs:
        return SeatHitForecast(0, None, None)
    return SeatHitForecast(
        len(pairs), math.fsum(probability for probability, _ in pairs), sum(target == 1 for _, target in pairs),
    )


@dataclass(frozen=True, slots=True)
class DailyPrecision:
    trade_date: date
    selected: int | None
    pending: int
    known_hits: int
    top_three_hits: int
    first_hits: int
    hit_forecast: SeatHitForecast | None

    @property
    def unknown(self) -> int:
        return BASELINE_SEATS if self.selected is None else self.pending


def _daily_precision(trade_date: date, day: BaselineDay | None) -> DailyPrecision:
    if day is None:
        return DailyPrecision(trade_date, None, 0, 0, 0, 0, None)
    hits = tuple(seat.outcome is TargetOutcome.HIT for seat in day.seats)
    return DailyPrecision(
        trade_date, len(hits), sum(seat.outcome is TargetOutcome.PENDING for seat in day.seats),
        sum(hits), sum(hits[:3]), sum(hits[:1]), _hit_forecast(_calibration_pairs(day.seats)),
    )


@dataclass(frozen=True, slots=True)
class ActionOutcomes:
    category: str
    selected: int
    hits: int
    pending: int


def _actions(seats: tuple[BaselineSeat, ...]) -> tuple[ActionOutcomes, ...]:
    vetoes = tuple(item for item in seats if item.veto_origins or item.veto_without_origin)
    groups = (
        *((action.value, tuple(item for item in seats if item.action is action)) for action in RecommendationAction),
        ("risk_veto", vetoes),
        ("local_only", tuple(item for item in vetoes if item.veto_origins == ("local",))),
        ("deepseek_only", tuple(item for item in vetoes if item.veto_origins == ("deepseek",))),
        ("both", tuple(item for item in vetoes if len(item.veto_origins) == 2)),
        ("source_unknown", tuple(item for item in vetoes if item.veto_without_origin)),
    )
    return tuple(ActionOutcomes(
        category, len(group), sum(item.outcome is TargetOutcome.HIT for item in group),
        sum(item.outcome is TargetOutcome.PENDING for item in group),
    ) for category, group in groups)


@dataclass(frozen=True, slots=True)
class BaselineMetrics:
    """Known empty seats cannot hit. An absent freeze leaves all six unknown."""

    requested_days: int
    frozen_days: int
    settled_days: int
    selected: int
    pending: int
    hits: int
    settled_day_hits: int
    settled_day_seats: int
    daily: tuple[DailyPrecision, ...]
    one_or_more_days: int
    two_or_more_days: int
    top_three_hits: int
    first_hits: int
    longest_miss_streak: int | None
    coverage_days: int
    model_inputs: int
    model_outputs: int
    return_count: int
    negative_returns: int
    losses_at_least_five_pct: int
    mean_return_pct: float | None
    worst_return_pct: float | None
    hit_forecast: SeatHitForecast
    seat_calibration: ProbabilityErrors
    pipeline_losses: PipelineLosses
    actions: tuple[ActionOutcomes, ...]


def MeasureBaseline(
    days: tuple[BaselineDay, ...], calendar: tuple[date, ...], *, common_only: bool = False,
) -> BaselineMetrics:
    by_date = {day.trade_date: day for day in days}
    if (
        len(by_date) != len(days) or tuple(sorted(set(calendar))) != calendar
        or not by_date.keys() <= set(calendar) or common_only and any(not day.complete for day in days)
    ):
        raise ValueError("baseline_evaluation_dates_invalid")
    sequence = tuple(_daily_precision(day, by_date.get(day)) for day in calendar)
    complete = tuple(row for row in sequence if not row.unknown)
    longest = current = 0
    for row in sequence:
        current = current + 1 if not row.unknown and not row.known_hits else 0
        longest = max(current, longest)
    daily = complete if common_only else sequence
    seats = tuple(seat for day in days for seat in day.seats)
    mature = tuple(seat for seat in seats if seat.outcome is not TargetOutcome.PENDING)
    calibration = _calibration_pairs(seats)
    returns = tuple(seat.actual_return_pct for seat in mature if seat.actual_return_pct is not None)
    return BaselineMetrics(
        requested_days=len(daily),
        frozen_days=len(days),
        settled_days=len(complete),
        selected=len(seats),
        pending=len(seats) - len(mature),
        hits=sum(row.known_hits for row in daily),
        settled_day_hits=sum(row.known_hits for row in complete),
        settled_day_seats=sum(row.selected for row in complete if row.selected is not None),
        daily=daily,
        one_or_more_days=sum(row.known_hits >= 1 for row in complete),
        two_or_more_days=sum(row.known_hits >= 2 for row in complete),
        top_three_hits=sum(row.top_three_hits for row in complete),
        first_hits=sum(row.first_hits for row in complete),
        longest_miss_streak=longest if complete else None,
        coverage_days=sum(day.model_inputs is not None for day in days),
        model_inputs=sum(day.model_inputs for day in days if day.model_inputs is not None),
        model_outputs=sum(day.model_outputs for day in days if day.model_outputs is not None),
        return_count=len(returns),
        negative_returns=sum(value < 0 for value in returns),
        losses_at_least_five_pct=sum(value <= -5 for value in returns),
        mean_return_pct=fmean(returns) if returns else None,
        worst_return_pct=min(returns, default=None),
        hit_forecast=_hit_forecast(calibration),
        seat_calibration=MeasureProbabilityErrors(calibration),
        pipeline_losses=MeasurePipelineLosses(tuple(day.stage_snapshots for day in days)),
        actions=_actions(seats),
    )
