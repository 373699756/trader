"""Group C formal decisions, maturity and comparable fixed-seat observations."""

from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import date, datetime
from statistics import fmean

from trader.recommendation.domain.market.models import Board
from trader.recommendation.domain.outcomes.target_outcome import TargetOutcome
from trader.training.domain.evaluation.probability_errors import MeasureProbabilityErrors, ProbabilityErrors
from trader.training.domain.model_quality import ModelQuality

BASELINE_SEATS = 6


@dataclass(frozen=True, slots=True)
class BaselineSeat:
    probability: float
    outcome: TargetOutcome
    actual_return_pct: float | None
    board: Board | None = None
    code: str | None = None
    d25_returns_pct: tuple[float, float, float, float] | None = None

    def __post_init__(self) -> None:
        if (
            type(self.probability) not in (int, float) or not 0 <= self.probability <= 1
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


@dataclass(frozen=True, slots=True)
class BaselineObservation:
    day: BaselineDay | None
    reason: str | None

    def __post_init__(self) -> None:
        if (self.day is None) != bool(self.reason):
            raise ValueError("baseline_observation_requires_evidence_or_reason")


@dataclass(frozen=True, slots=True)
class DailyPrecision:
    trade_date: date
    selected: int | None
    pending: int
    known_hits: int
    top_three_hits: int
    first_hits: int

    @property
    def unknown(self) -> int:
        return BASELINE_SEATS if self.selected is None else self.pending


def _daily_precision(trade_date: date, day: BaselineDay | None) -> DailyPrecision:
    if day is None:
        return DailyPrecision(trade_date, None, 0, 0, 0, 0)
    hits = tuple(seat.outcome is TargetOutcome.HIT for seat in day.seats)
    return DailyPrecision(
        trade_date, len(hits), sum(seat.outcome is TargetOutcome.PENDING for seat in day.seats),
        sum(hits), sum(hits[:3]), sum(hits[:1]),
    )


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
    seat_calibration: ProbabilityErrors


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
        seat_calibration=MeasureProbabilityErrors(tuple(
            (seat.probability, float(seat.outcome is TargetOutcome.HIT)) for seat in mature
        )),
    )
