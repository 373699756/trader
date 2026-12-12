"""Group C formal decisions, maturity and comparable fixed-seat observations."""

from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import date, datetime
from statistics import fmean

from trader.recommendation.domain.outcomes.target_outcome import TargetOutcome
from trader.training.domain.evaluation.probability_errors import MeasureProbabilityErrors, ProbabilityErrors
from trader.training.domain.model_quality import ModelQuality

BASELINE_SEATS = 6


@dataclass(frozen=True, slots=True)
class BaselineSeat:
    probability: float
    outcome: TargetOutcome
    actual_return_pct: float | None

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
    coverage_days: int
    model_inputs: int
    model_outputs: int
    return_count: int
    negative_returns: int
    losses_at_least_five_pct: int
    mean_return_pct: float | None
    worst_return_pct: float | None
    seat_calibration: ProbabilityErrors


def MeasureBaseline(days: tuple[BaselineDay, ...], requested_days: int) -> BaselineMetrics:
    if (
        type(requested_days) is not int or not 0 <= len(days) <= requested_days
        or len({day.trade_date for day in days}) != len(days)
    ):
        raise ValueError("baseline_evaluation_dates_invalid")
    seats = tuple(seat for day in days for seat in day.seats)
    mature = tuple(seat for seat in seats if seat.outcome is not TargetOutcome.PENDING)
    complete = tuple(day for day in days if day.complete)
    returns = tuple(seat.actual_return_pct for seat in mature if seat.actual_return_pct is not None)
    return BaselineMetrics(
        requested_days=requested_days,
        frozen_days=len(days),
        settled_days=len(complete),
        selected=len(seats),
        pending=len(seats) - len(mature),
        hits=sum(seat.outcome is TargetOutcome.HIT for seat in mature),
        settled_day_hits=sum(seat.outcome is TargetOutcome.HIT for day in complete for seat in day.seats),
        settled_day_seats=sum(len(day.seats) for day in complete),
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
