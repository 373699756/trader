"""Paired diagnostics on four company replays and their common matured outcomes."""

from __future__ import annotations

import math
from collections import Counter
from dataclasses import dataclass
from datetime import date, datetime
from fractions import Fraction
from typing import Literal

from trader.training.domain.evaluation.baseline import MeasureSeatTurnover
from trader.training.domain.evaluation.selection_experiment import SELECTION_COST_BPS, MaximumExcessDrawdown

CompanyReplayArm = Literal["baseline", "risk", "financial", "combined"]
CompanyReplaySeats = Literal["fixed", "executable"]
CompanyReplayCosts = tuple[float, float, float]
CompanyReplayComparison = Literal["risk_minus_baseline", "financial_minus_baseline", "combined_minus_baseline", "interaction"]
CompanyReplayRiskComparison = Literal["risk_minus_baseline", "combined_minus_financial"]

COMPANY_REPLAY_ARMS: tuple[CompanyReplayArm, ...] = ("baseline", "risk", "financial", "combined")
_SEAT_GROUPS: tuple[CompanyReplaySeats, ...] = ("fixed", "executable")
_SEATS = 6


@dataclass(frozen=True)
class CompanyReplayRejection:
    code: str
    reasons: tuple[str, ...]

    def __post_init__(self) -> None:
        if not self.reasons or tuple(sorted(set(self.reasons))) != self.reasons:
            raise ValueError("company replay rejection requires unique ordered reasons")


@dataclass(frozen=True)
class CompanyReplaySelection:
    arm: CompanyReplayArm
    fixed: tuple[str, ...]
    executable: tuple[str, ...]
    rejections: tuple[CompanyReplayRejection, ...] = ()

    def __post_init__(self) -> None:
        if (
            self.arm not in COMPANY_REPLAY_ARMS
            or len(self.fixed) > _SEATS
            or len(set(self.fixed)) != len(self.fixed)
            or len(set(self.executable)) != len(self.executable)
            or not set(self.executable).issubset(self.fixed)
            or any(len(code) != 6 or not code.isascii() or not code.isdigit() for code in self.fixed)
        ):
            raise ValueError("company replay must retain ordered fixed seats and their executable subset")
        if self.executable != tuple(code for code in self.fixed if code in self.executable):
            raise ValueError("company replay executable order must follow fixed seats")
        rejected = tuple(item.code for item in self.rejections)
        if set(rejected).intersection(self.fixed) or len(set(rejected)) != len(rejected):
            raise ValueError("company replay hard rejection cannot share a fixed seat")

    def seats(self, seat_group: CompanyReplaySeats) -> tuple[str, ...]:
        return self.fixed if seat_group == "fixed" else self.executable


@dataclass(frozen=True)
class CompanyReplayOutcome:
    code: str
    hit: bool | None
    entry_tradable: bool | None
    exit_untradable: bool | None
    severe_loss: bool | None
    pre_cost_excess_returns: tuple[Fraction, ...] | None

    def __post_init__(self) -> None:
        if len(self.code) != 6 or not self.code.isascii() or not self.code.isdigit():
            raise ValueError("company replay outcome code is invalid")
        if any(
            value is not None and type(value) is not bool
            for value in (self.hit, self.entry_tradable, self.exit_untradable, self.severe_loss)
        ):
            raise ValueError("company replay outcome flags require explicit evidence")
        if self.pre_cost_excess_returns is not None and (
            len(self.pre_cost_excess_returns) not in {1, 4}
            or any(not isinstance(value, Fraction) or not math.isfinite(value) for value in self.pre_cost_excess_returns)
        ):
            raise ValueError("company replay outcome horizons are invalid")

    @property
    def pre_cost_return(self) -> Fraction | None:
        values = self.pre_cost_excess_returns
        return None if values is None else sum(values, Fraction()) / len(values)


@dataclass(frozen=True, slots=True)
class ReplaySignal:
    """One original decision, retained across the blind/settlement boundary."""

    code: str
    price: float | None
    source_time: datetime
    stage: str
    detail: str | None
    atr20_pct: float | None
    board: str
    industry: str
    rank_before_board: int | None
    rank: int | None
    tied_for_seat: bool | None
    local_score: float | None
    ranking_score: float | None
    target_probability: float | None
    filter_reasons: tuple[str, ...]
    skip_reason: str | None
    action_reason: str | None


@dataclass(frozen=True, slots=True)
class FallbackPrediction:
    """A saved fallback seat's target and comparable close change, without a trade assumption."""

    code: str
    hit: bool | None
    close_return_pct: float | None
    down_five: bool | None


@dataclass(frozen=True, slots=True)
class ReplayStageCase:
    """One known missed hit or selected loss, valued on the target's comparable closes."""

    signal: ReplaySignal
    close_return_pct: float
    hit: bool
    entry_tradable: bool | None


@dataclass(frozen=True, slots=True)
class ReplayStageMetrics:
    trade_date: date
    stage: str
    detail: str | None
    count: int
    hits: int
    unknown_targets: int
    losses_at_least_five_percent: int
    unknown_close_returns: int
    cases: tuple[ReplayStageCase, ...]


@dataclass(frozen=True, slots=True)
class ReplayRankMember:
    signal: ReplaySignal
    outcome: CompanyReplayOutcome | None
    close_return_pct: float | None
    down_five: bool | None
    mae_pct: float | None


@dataclass(frozen=True, slots=True)
class ReplayRankBand:
    trade_date: date
    group: str
    count: int
    fixed: int
    executable: int
    known_targets: int
    hits: int
    expected_hits: float | None
    known_closes: int
    losses_at_least_five_percent: int
    mean_close_return_pct: float | None
    known_entries: int
    untradable_entries: int
    known_mae: int
    worst_known_mae_pct: float | None
    known_risk_outcomes: int
    severe_losses: int
    mean_net_excess_returns: CompanyReplayCosts | None


@dataclass(frozen=True)
class CompanyReplayDay:
    trade_date: date
    selections: tuple[CompanyReplaySelection, ...]
    outcomes: tuple[CompanyReplayOutcome, ...]
    baseline_stages: tuple[ReplayStageMetrics, ...] = ()
    rank_members: tuple[ReplayRankMember, ...] = ()

    def __post_init__(self) -> None:
        if tuple(item.arm for item in self.selections) != COMPANY_REPLAY_ARMS:
            raise ValueError("company replay requires the same four arms on every trading day")
        selected = {code for item in self.selections for code in item.fixed}
        if any(rejection.code not in selected for selection in self.selections for rejection in selection.rejections):
            raise ValueError("company replay rejections must reference a fixed seat from another arm")
        outcome_codes = {item.code for item in self.outcomes}
        if len(outcome_codes) != len(self.outcomes) or not outcome_codes.issubset(selected):
            raise ValueError("company replay outcomes must uniquely reference the union of fixed seats")


@dataclass(frozen=True)
class CompanyReplaySeatMetrics:
    arm: CompanyReplayArm
    seat_group: CompanyReplaySeats
    seats: int
    empty_slots: int
    empty_days: int
    known_targets: int
    hits: int
    known_risk_outcomes: int
    severe_losses: int
    known_entries: int
    untradable_entries: int
    known_exits: int
    untradable_exits: int
    known_return_days: int
    unknown_return_days: int
    selected_return_count: int
    mean_six_slot_net_excess_returns: CompanyReplayCosts | None
    mean_selected_net_excess_returns: CompanyReplayCosts | None
    maximum_drawdowns: CompanyReplayCosts | None
    turnover_pairs: int
    turnover: float | None


@dataclass(frozen=True)
class CompanyReplayEffect:
    comparison: CompanyReplayComparison
    seat_group: CompanyReplaySeats
    paired_days: int
    mean_six_slot_net_excess_delta: CompanyReplayCosts | None
    selected_paired_days: int
    mean_selected_net_excess_delta: CompanyReplayCosts | None


@dataclass(frozen=True)
class CompanyReplayRiskEffect:
    comparison: CompanyReplayRiskComparison
    newly_rejected_seats: int
    known_profit_outcomes: int
    profitable_at_20bp: int
    known_risk_outcomes: int
    severe_losses: int
    reason_counts: tuple[tuple[str, int], ...]


@dataclass(frozen=True)
class CompanyReplayMetrics:
    trade_dates: tuple[date, ...]
    seats: tuple[CompanyReplaySeatMetrics, ...]
    effects: tuple[CompanyReplayEffect, ...]
    risk_effects: tuple[CompanyReplayRiskEffect, ...]
    baseline_stages: tuple[ReplayStageMetrics, ...]
    baseline_rank_bands: tuple[ReplayRankBand, ...]


@dataclass(frozen=True)
class _SeatDay:
    codes: frozenset[str]
    outcomes: tuple[CompanyReplayOutcome, ...]
    net_totals: CompanyReplayCosts | None


def EvaluateCompanyReplay(days: tuple[CompanyReplayDay, ...]) -> CompanyReplayMetrics:
    dates = tuple(day.trade_date for day in days)
    if not dates or dates != tuple(sorted(set(dates))):
        raise ValueError("company replay dates must be nonempty, sorted and unique")

    metrics: list[CompanyReplaySeatMetrics] = []
    effects: list[CompanyReplayEffect] = []
    outcomes_by_day = tuple({outcome.code: outcome for outcome in day.outcomes} for day in days)
    for seat_group in _SEAT_GROUPS:
        arms: list[tuple[_SeatDay, ...]] = []
        for index, arm in enumerate(COMPANY_REPLAY_ARMS):
            seat_days = tuple(
                _seat_day(day.selections[index].seats(seat_group), outcomes)
                for day, outcomes in zip(days, outcomes_by_day, strict=True)
            )
            metrics.append(_seat_metrics(arm, seat_group, seat_days))
            arms.append(seat_days)
        effects.extend(_paired_effects(seat_group, arms))
    return CompanyReplayMetrics(
        dates,
        tuple(metrics),
        tuple(effects),
        (
            _risk_effect("risk_minus_baseline", days, outcomes_by_day, previous=0, candidate=1),
            _risk_effect("combined_minus_financial", days, outcomes_by_day, previous=2, candidate=3),
        ),
        tuple(stage for day in days for stage in day.baseline_stages),
        tuple(band for day in days if day.baseline_stages for band in _rank_bands(day)),
    )


def _rank_bands(day: CompanyReplayDay) -> tuple[ReplayRankBand, ...]:
    """The two pre-cap bands may both contain actual seats. Never infer membership from outcomes."""
    original = day.selections[0]
    members = day.rank_members
    outcomes = {item.signal.code: item.outcome for item in members if item.outcome is not None}

    def measure(name: str, group: tuple[ReplayRankMember, ...]) -> ReplayRankBand:
        codes = tuple(item.signal.code for item in group)
        evaluated = _seat_day(codes, outcomes)
        known = evaluated.outcomes
        known_targets = sum(row.hit is not None for row in known)
        closes = tuple(item.close_return_pct for item in group if item.close_return_pct is not None)
        adverse = tuple(item.mae_pct for item in group if item.mae_pct is not None)
        probabilities = tuple(item.signal.target_probability for item in group if item.signal.target_probability is not None)
        return ReplayRankBand(
            trade_date=day.trade_date, group=name, count=len(codes),
            fixed=sum(code in original.fixed for code in codes),
            executable=sum(code in original.executable for code in codes),
            known_targets=known_targets,
            hits=sum(row.hit is True for row in known),
            expected_hits=math.fsum(probabilities) if group and len(probabilities) == len(group) == known_targets else None,
            known_closes=len(closes),
            losses_at_least_five_percent=sum(item.down_five is True for item in group),
            mean_close_return_pct=math.fsum(closes) / len(group) if group and len(closes) == len(group) else None,
            known_entries=sum(row.entry_tradable is not None for row in known),
            untradable_entries=sum(row.entry_tradable is False for row in known),
            known_mae=len(adverse), worst_known_mae_pct=min(adverse, default=None),
            known_risk_outcomes=sum(row.severe_loss is not None for row in known),
            severe_losses=sum(row.severe_loss is True for row in known),
            mean_net_excess_returns=(
                _mean_costs((evaluated.net_totals,), len(group)) if evaluated.net_totals is not None else None
            ),
        )

    return (
        measure("first_six", tuple(m for m in members if m.signal.rank_before_board in range(1, 7))),
        measure("seven_to_twenty", tuple(m for m in members if m.signal.rank_before_board in range(7, 21))),
        measure("fixed", tuple(m for m in members if m.signal.code in original.fixed)),
        measure("executable", tuple(m for m in members if m.signal.code in original.executable)),
    )


def _seat_day(codes: tuple[str, ...], outcomes: dict[str, CompanyReplayOutcome]) -> _SeatDay:
    selected = frozenset(codes)
    known = tuple(outcomes[code] for code in codes if code in outcomes)
    if len(known) != len(codes):
        return _SeatDay(selected, known, None)
    pre_cost_returns: list[Fraction] = []
    for outcome in known:
        if outcome.entry_tradable is False:
            # Keep this seat in the selection count, with no trade and no cost.
            continue
        pre_cost = outcome.pre_cost_return
        if outcome.entry_tradable is None or pre_cost is None or outcome.exit_untradable is None:
            return _SeatDay(selected, known, None)
        # The established exit valuation remains in the outcome even on an untradable exit.
        pre_cost_returns.append(pre_cost)
    return _SeatDay(selected, known, _net_totals(pre_cost_returns))


def _net_totals(pre_cost_returns: list[Fraction]) -> CompanyReplayCosts:
    gross = sum(pre_cost_returns, Fraction())
    count = len(pre_cost_returns)
    return (
        float(gross - Fraction(count * SELECTION_COST_BPS[0], 10_000)),
        float(gross - Fraction(count * SELECTION_COST_BPS[1], 10_000)),
        float(gross - Fraction(count * SELECTION_COST_BPS[2], 10_000)),
    )


def _seat_metrics(
    arm: CompanyReplayArm, seat_group: CompanyReplaySeats, days: tuple[_SeatDay, ...]
) -> CompanyReplaySeatMetrics:
    outcomes = tuple(outcome for day in days for outcome in day.outcomes)
    returns = tuple(day.net_totals for day in days if day.net_totals is not None)
    seats = sum(len(day.codes) for day in days)
    selected_count = sum(len(day.codes) for day in days if day.net_totals is not None)
    pairs, turnover = MeasureSeatTurnover(day.codes for day in days)
    return CompanyReplaySeatMetrics(
        arm=arm,
        seat_group=seat_group,
        seats=seats,
        empty_slots=len(days) * _SEATS - seats,
        empty_days=sum(not day.codes for day in days),
        known_targets=sum(outcome.hit is not None for outcome in outcomes),
        hits=sum(outcome.hit is True for outcome in outcomes),
        known_risk_outcomes=sum(outcome.severe_loss is not None for outcome in outcomes),
        severe_losses=sum(outcome.severe_loss is True for outcome in outcomes),
        known_entries=sum(outcome.entry_tradable is not None for outcome in outcomes),
        untradable_entries=sum(outcome.entry_tradable is False for outcome in outcomes),
        known_exits=sum(outcome.exit_untradable is not None for outcome in outcomes),
        untradable_exits=sum(outcome.exit_untradable is True for outcome in outcomes),
        known_return_days=len(returns),
        unknown_return_days=len(days) - len(returns),
        selected_return_count=selected_count,
        mean_six_slot_net_excess_returns=_mean_costs(returns, len(returns) * _SEATS),
        mean_selected_net_excess_returns=_mean_costs(returns, selected_count),
        maximum_drawdowns=_maximum_drawdowns(returns) if len(returns) == len(days) else None,
        turnover_pairs=pairs,
        turnover=turnover,
    )


def _maximum_drawdowns(totals: tuple[CompanyReplayCosts, ...]) -> CompanyReplayCosts:
    primary, robust, stress = (
        MaximumExcessDrawdown(tuple(day[i] / _SEATS for day in totals)) for i in range(len(SELECTION_COST_BPS))
    )
    return primary, robust, stress


def _paired_effects(
    seat_group: CompanyReplaySeats, arms: list[tuple[_SeatDay, ...]],
) -> tuple[CompanyReplayEffect, ...]:
    comparisons: tuple[tuple[CompanyReplayComparison, tuple[float, ...]], ...] = (
        ("risk_minus_baseline", (-1.0, 1.0, 0.0, 0.0)),
        ("financial_minus_baseline", (-1.0, 0.0, 1.0, 0.0)),
        ("combined_minus_baseline", (-1.0, 0.0, 0.0, 1.0)),
        ("interaction", (1.0, -1.0, -1.0, 1.0)),
    )
    result: list[CompanyReplayEffect] = []
    for comparison, weights in comparisons:
        involved = tuple((weight, days) for weight, days in zip(weights, arms, strict=True) if weight)
        paired = tuple(
            index for index in range(len(arms[0]))
            if all(days[index].net_totals is not None for _, days in involved)
        )
        # Cash days have a six-slot return but no per-selection observation.
        nonempty = tuple(index for index in paired if all(days[index].codes for _, days in involved))
        result.append(CompanyReplayEffect(
            comparison=comparison,
            seat_group=seat_group,
            paired_days=len(paired),
            mean_six_slot_net_excess_delta=_paired_delta(involved, paired, per_selection=False),
            selected_paired_days=len(nonempty),
            mean_selected_net_excess_delta=_paired_delta(involved, nonempty, per_selection=True),
        ))
    return tuple(result)


def _paired_delta(
    arms: tuple[tuple[float, tuple[_SeatDay, ...]], ...], indices: tuple[int, ...], *, per_selection: bool,
) -> CompanyReplayCosts | None:
    if not indices:
        return None
    terms = []
    for weight, days in arms:
        denominator = sum(len(days[index].codes) for index in indices) if per_selection else len(indices) * _SEATS
        for index in indices:
            values = days[index].net_totals
            if values is None:
                raise ValueError("paired company replay requires complete daily returns")
            terms.append((weight / denominator, values))
    return (
        math.fsum(weight * value[0] for weight, value in terms),
        math.fsum(weight * value[1] for weight, value in terms),
        math.fsum(weight * value[2] for weight, value in terms),
    )


def _mean_costs(values: tuple[CompanyReplayCosts, ...], denominator: int) -> CompanyReplayCosts | None:
    if not denominator:
        return None
    return (
        math.fsum(value[0] for value in values) / denominator,
        math.fsum(value[1] for value in values) / denominator,
        math.fsum(value[2] for value in values) / denominator,
    )


def _risk_effect(
    comparison: CompanyReplayRiskComparison,
    days: tuple[CompanyReplayDay, ...],
    outcomes_by_day: tuple[dict[str, CompanyReplayOutcome], ...],
    *,
    previous: int,
    candidate: int,
) -> CompanyReplayRiskEffect:
    rejected = 0
    observed: list[CompanyReplayOutcome] = []
    reasons: Counter[str] = Counter()
    for day, outcomes in zip(days, outcomes_by_day, strict=True):
        previous_fixed = frozenset(day.selections[previous].fixed)
        for rejection in day.selections[candidate].rejections:
            if rejection.code in previous_fixed:
                rejected += 1
                reasons.update(rejection.reasons)
                if rejection.code in outcomes:
                    observed.append(outcomes[rejection.code])
    comparable_returns = tuple(
        pre_cost
        for outcome in observed
        if outcome.entry_tradable is True
        and outcome.exit_untradable is False
        and (pre_cost := outcome.pre_cost_return) is not None
    )
    return CompanyReplayRiskEffect(
        comparison=comparison,
        newly_rejected_seats=rejected,
        known_profit_outcomes=len(comparable_returns),
        profitable_at_20bp=sum(value > Fraction(SELECTION_COST_BPS[0], 10_000) for value in comparable_returns),
        known_risk_outcomes=sum(outcome.severe_loss is not None for outcome in observed),
        severe_losses=sum(outcome.severe_loss is True for outcome in observed),
        reason_counts=tuple(sorted(reasons.items())),
    )


__all__ = [
    "COMPANY_REPLAY_ARMS",
    "CompanyReplayArm",
    "CompanyReplayCosts",
    "CompanyReplayDay",
    "CompanyReplayEffect",
    "CompanyReplayMetrics",
    "CompanyReplayOutcome",
    "CompanyReplayRejection",
    "CompanyReplayRiskEffect",
    "CompanyReplaySeatMetrics",
    "CompanyReplaySelection",
    "EvaluateCompanyReplay",
    "FallbackPrediction",
    "ReplayRankBand",
    "ReplayRankMember",
    "ReplaySignal",
    "ReplayStageCase",
    "ReplayStageMetrics",
]
