"""Compare frozen downside decisions with an equal number of the original leading seats."""

from __future__ import annotations

import math
from collections import Counter
from dataclasses import dataclass
from datetime import date

from trader.recommendation.domain.outcomes.target_outcome import TargetOutcome
from trader.recommendation.domain.publication.models import RecommendationAction
from trader.training.domain.evaluation.frozen_baseline import BASELINE_SEATS, BaselineDay, BaselineSeat
from trader.training.domain.evaluation.selection_experiment import SELECTION_COST_BPS


@dataclass(frozen=True, slots=True)
class ClosePerformance:
    slots: int
    selected: int
    known_hits: int
    pending: int
    priced: int
    negative: int | None
    losses_at_least_five_pct: int | None
    mean_pct: float | None
    fixed_six_mean_pct: float | None
    after_cost_mean_pct: tuple[float, ...] | None
    fixed_six_after_cost_mean_pct: tuple[float, ...] | None


@dataclass(frozen=True, slots=True)
class DownsideArm:
    actions: tuple[tuple[str, int], ...]
    selected: ClosePerformance
    executable: ClosePerformance | None


@dataclass(frozen=True, slots=True)
class DownsideGroups:
    original: DownsideArm
    downside_pass: DownsideArm | None
    first_k: DownsideArm | None


@dataclass(frozen=True, slots=True)
class DownsideDay:
    trade_date: date
    status: str
    actions: tuple[str | None, ...]
    pass_ranks: tuple[int, ...]
    unknown_ranks: tuple[int, ...]
    groups: DownsideGroups | None


@dataclass(frozen=True, slots=True)
class DownsideWindow:
    dates: tuple[date, ...]
    groups: DownsideGroups | None


@dataclass(frozen=True, slots=True)
class DownsideComparison:
    daily: tuple[DownsideDay, ...]
    observed: DownsideWindow
    strategy_common: DownsideWindow
    all_common: DownsideWindow


def _performance(seats: tuple[BaselineSeat, ...], slots: int) -> ClosePerformance:
    prices = tuple(s.actual_return_pct for s in seats if s.actual_return_pct is not None)
    complete = len(prices) == len(seats)
    gross = math.fsum(prices)
    # Prices are percentage points. Charge each retained seat once, including for a D25 four-close mean.
    net = tuple(gross - len(seats) * cost / 100 for cost in SELECTION_COST_BPS)
    return ClosePerformance(
        slots=slots, selected=len(seats),
        known_hits=sum(s.outcome is TargetOutcome.HIT for s in seats),
        pending=sum(s.outcome is TargetOutcome.PENDING for s in seats),
        priced=len(prices),
        negative=sum(value < 0 for value in prices) if complete else None,
        losses_at_least_five_pct=sum(value <= -5 for value in prices) if complete else None,
        mean_pct=gross / len(seats) if complete and seats else None,
        fixed_six_mean_pct=gross / slots if complete else None,
        after_cost_mean_pct=tuple(value / len(seats) for value in net) if complete and seats else None,
        fixed_six_after_cost_mean_pct=tuple(value / slots for value in net) if complete else None,
    )


def _arm(seats: tuple[BaselineSeat, ...], slots: int) -> DownsideArm:
    actions = Counter(seat.action.value if seat.action is not None else "unknown" for seat in seats)
    executable = tuple(seat for seat in seats if seat.action is RecommendationAction.EXECUTABLE)
    return DownsideArm(
        tuple(sorted(actions.items())), _performance(seats, slots),
        _performance(executable, slots) if "unknown" not in actions else None,
    )


def _groups(days: tuple[BaselineDay, ...]) -> DownsideGroups:
    slots = BASELINE_SEATS * len(days)
    original = tuple(seat for day in days for seat in day.seats)
    if any(seat.downside_status is None for seat in original):
        return DownsideGroups(_arm(original, slots), None, None)
    # Determine k independently on every day from the frozen flag alone. Keep the original rank order.
    kept = tuple(tuple(seat for seat in day.seats if seat.downside_status == "pass") for day in days)
    first = tuple(seat for day, subset in zip(days, kept, strict=True) for seat in day.seats[:len(subset)])
    return DownsideGroups(
        _arm(original, slots), _arm(tuple(seat for subset in kept for seat in subset), slots), _arm(first, slots),
    )


def _daily(trade_date: date, day: BaselineDay | None) -> DownsideDay:
    if day is None:
        return DownsideDay(trade_date, "missing", (), (), (), None)
    unknown = tuple(rank for rank, seat in enumerate(day.seats, 1) if seat.downside_status is None)
    passed = tuple(rank for rank, seat in enumerate(day.seats, 1) if seat.downside_status == "pass")
    if unknown:
        status = "downside_unknown"
    elif not day.complete:
        status = "pending"
    elif any(seat.actual_return_pct is None for seat in day.seats):
        status = "price_missing"
    else:
        status = "paired"
    return DownsideDay(
        trade_date, status, tuple(seat.action.value if seat.action else None for seat in day.seats),
        passed, unknown, _groups((day,)),
    )


def DownsideDates(days: tuple[BaselineDay, ...]) -> frozenset[date]:
    """Use the same dates for every arm, including genuine empty freezes but excluding absent observations."""
    return frozenset(
        day.trade_date for day in days
        if all(seat.downside_status is not None and seat.actual_return_pct is not None for seat in day.seats)
    )


def MeasureDownsideComparison(
    days: tuple[BaselineDay, ...], dates: tuple[date, ...], *, strategy_common: frozenset[date], all_common: frozenset[date],
) -> DownsideComparison:
    by_date = {day.trade_date: day for day in days}
    observed = DownsideDates(days)
    if (
        len(by_date) != len(days) or dates != tuple(sorted(set(dates)))
        or not by_date.keys() <= set(dates) or not all_common <= strategy_common <= observed
    ):
        raise ValueError("baseline_downside_dates_invalid")

    def window(included: frozenset[date]) -> DownsideWindow:
        selected = tuple(sorted(included))
        return DownsideWindow(selected, _groups(tuple(by_date[day] for day in selected)) if selected else None)

    return DownsideComparison(
        tuple(_daily(day, by_date.get(day)) for day in dates),
        window(observed), window(strategy_common), window(all_common),
    )
