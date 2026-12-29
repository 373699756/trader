"""Paired daily development diagnostics. They cannot authorize a terminal run or production use."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from datetime import date
from math import isclose, isfinite
from statistics import fmean

from trader.recommendation.domain.publication.models import Strategy
from trader.training.domain.evaluation.frozen_baseline import BASELINE_SEATS
from trader.training.domain.evaluation.paired_statistics import (
    FixedFamilyHolm,
    PairedMovingBlockStatistics,
    PreregisteredBootstrapPlan,
    PreregisteredBootstrapResult,
    PreregisteredHolmFreeze,
)
from trader.training.domain.evaluation.study_selection import SelectionDay

_COSTS = (20, 50, 100)
MINIMUM_REGIME_DAYS = 40
_FORMAL_GAPS = (
    "point_in_time_tradability_unverified", "industry_history_unverified", "intraday_entry_unverified",
    "constrained_oracle_unverified", "mae_atr_unverified", "untradable_exit_unverified", "delayed_exit_unverified",
    "capacity_unverified", "slippage_unverified", "independent_confirmation_missing", "terminal_holdout_unopened",
)


@dataclass(frozen=True, slots=True)
class StudyCostInference:
    cost_bps: int
    mean_net_pct: float | None
    mean_excess_pct: float | None
    mean_increment_pct: float | None
    net: PreregisteredBootstrapResult | None
    increment: PreregisteredBootstrapResult | None


@dataclass(frozen=True, slots=True)
class StudySegment:
    key: int
    days: int
    precision_at_6: float | None
    precision_increment: float | None
    mean_excess_20bp_pct: float | None
    mean_increment_20bp_pct: float | None


@dataclass(frozen=True, slots=True)
class StudyRisk:
    loss_rate: float | None
    turnover: float | None
    max_drawdown_pct: float | None


@dataclass(frozen=True, slots=True)
class _InferenceInputs:
    candidate_id: str
    days: int
    hit_rate: PreregisteredBootstrapResult
    costs: tuple[StudyCostInference, ...]
    recall: PreregisteredBootstrapResult
    risk: StudyRisk
    control_risk: StudyRisk
    years: tuple[StudySegment, ...]
    regimes: tuple[StudySegment, ...]
    failures: tuple[str, ...]

    @property
    def joint_p_value(self) -> float | None:
        # Intersection-union test. A candidate must improve hits and both cost cases together.
        tests = (self.hit_rate, *(test for cost in self.costs[:2] for test in (cost.net, cost.increment)))
        if any(test is None or test.p_value is None for test in tests):
            return None
        return max(test.p_value for test in tests if test is not None and test.p_value is not None)


@dataclass(frozen=True, slots=True)
class StudyInference(_InferenceInputs):
    holm: PreregisteredHolmFreeze
    evidence_gaps: tuple[str, ...] = _FORMAL_GAPS

    @property
    def proxy_passed(self) -> bool:
        return not self.failures

    @property
    def terminal_eligible(self) -> bool:
        return False


def _validate(days: tuple[SelectionDay, ...]) -> None:
    previous = None
    for day in days:
        seats = day.selected
        if (
            type(day.trade_date) is not date or (previous is not None and previous >= day.trade_date)
            or type(day.regime) is not int or day.regime not in (-1, 0, 1)
            or any(type(value) is not int for value in (seats.count, seats.hits, seats.pending, day.priced, day.severe_losses))
            or not 0 <= seats.hits <= seats.hits + seats.pending <= seats.count <= BASELINE_SEATS
            or not 0 <= day.severe_losses <= day.priced <= seats.count
            or (day.mean_return_pct is None) != (day.priced == 0)
        ):
            raise ValueError("study_inference_day_invalid")
        previous = day.trade_date
        if any(
            value is not None and (type(value) not in (int, float) or not isfinite(value))
            for value in (day.mean_return_pct, day.benchmark_pct, day.turnover, day.recall20, day.recall50)
        ) or any(value is not None and not 0 <= value <= 1 for value in (day.turnover, day.recall20, day.recall50)):
            raise ValueError("study_inference_metric_invalid")
        if not day.net_excess_pct:
            continue
        if day.benchmark_pct is None or day.priced != seats.count or len(day.net_excess_pct) != len(_COSTS):
            raise ValueError("study_inference_costs_invalid")
        for cost, value in zip(_COSTS, day.net_excess_pct, strict=True):
            expected = ((day.mean_return_pct or 0) - day.benchmark_pct - cost / 100) * seats.count / BASELINE_SEATS
            if type(value) not in (float, int) or not isfinite(value) or not isclose(value, expected, abs_tol=1e-9):
                raise ValueError("study_inference_costs_inconsistent")


def _segment(key: int, rows: tuple[tuple[SelectionDay, SelectionDay], ...]) -> StudySegment:
    mature = bool(rows) and all(not (a.selected.pending or b.selected.pending) for a, b in rows)
    priced = bool(rows) and all(a.net_excess_pct and b.net_excess_pct for a, b in rows)
    return StudySegment(
        key, len(rows),
        fmean(a.selected.hits / BASELINE_SEATS for a, _ in rows) if mature else None,
        fmean((a.selected.hits - b.selected.hits) / BASELINE_SEATS for a, b in rows) if mature else None,
        fmean(a.net_excess_pct[0] for a, _ in rows) if priced else None,
        fmean(a.net_excess_pct[0] - b.net_excess_pct[0] for a, b in rows) if priced else None,
    )


def _risk(days: tuple[SelectionDay, ...]) -> StudyRisk:
    priced = sum(day.priced for day in days)
    complete = all(day.priced == day.selected.count for day in days)
    losses = sum(day.severe_losses for day in days) / priced if priced and complete else None
    turnovers = tuple(day.turnover for day in days[1:] if day.turnover is not None)
    turnover = fmean(turnovers) if turnovers and len(turnovers) == len(days) - 1 else None
    if not days or not all(day.net_excess_pct for day in days):
        return StudyRisk(losses, turnover, None)
    total = peak = drawdown = 0.0
    for day in days:
        total += day.net_excess_pct[0]
        peak = max(peak, total)
        drawdown = max(drawdown, peak - total)
    return StudyRisk(losses, turnover, drawdown)


def _worsened(value: float | None, control: float | None) -> bool:
    return value is None or control is None or value > control


def _measure(
    identity: str, strategy: Strategy, name: str, control: tuple[SelectionDay, ...],
    days: tuple[SelectionDay, ...], check: Callable[[], None],
) -> _InferenceInputs:
    def bootstrap(
        metric: str, values: tuple[float, ...], paired: tuple[float, ...] | None = None,
    ) -> PreregisteredBootstrapResult:
        check()
        plan = PreregisteredBootstrapPlan(
            identity, 20260901, f"{name}:{metric}", 5 if strategy is Strategy.TOMORROW else 10, 10_000,
        )
        return PairedMovingBlockStatistics(values, paired_metric=paired, plan=plan)

    pairs = tuple(zip(days, control, strict=True)) if days else ()
    failures: list[str] = []
    if not pairs:
        failures.append("candidate_unavailable")
    complete = bool(pairs) and all(not (a.selected.pending or b.selected.pending) for a, b in pairs)
    if not complete:
        failures.append("paired_labels_missing")
    hits = bootstrap(
        "precision_at_6",
        tuple((a.selected.hits - b.selected.hits) / BASELINE_SEATS for a, b in pairs) if complete else (),
        tuple(a.selected.hits / BASELINE_SEATS for a, _ in pairs) if complete else (),
    )
    if hits.confidence_lower is None or hits.confidence_lower <= 0:
        failures.append("precision_increment_not_proven")
    priced = complete and all(a.net_excess_pct and b.net_excess_pct for a, b in pairs)
    if not priced:
        failures.append("paired_returns_missing")
    costs: list[StudyCostInference] = []
    for index, cost in enumerate(_COSTS):
        net_values = tuple(
            ((day.mean_return_pct or 0) - cost / 100) * day.selected.count / BASELINE_SEATS for day in days
        ) if priced else ()
        excess = tuple(day.net_excess_pct[index] for day in days) if priced else ()
        increments = tuple(a.net_excess_pct[index] - b.net_excess_pct[index] for a, b in pairs) if priced else ()
        net = increment = None
        if cost != 100:
            net = bootstrap(f"net_{cost}bp", net_values)
            increment = bootstrap(f"increment_{cost}bp", increments, excess)
            for metric, lower in (
                ("net", net.confidence_lower), ("excess", increment.paired_metric_confidence_lower),
                ("increment", increment.confidence_lower),
            ):
                if lower is None or lower <= 0:
                    failures.append(f"{metric}_{cost}bp_not_proven")
        costs.append(StudyCostInference(
            cost, fmean(net_values) if net_values else None, fmean(excess) if excess else None,
            fmean(increments) if increments else None, net, increment,
        ))

    recall20 = tuple(day.recall20 for day in days if day.recall20 is not None)
    recall50 = tuple(day.recall50 for day in days if day.recall50 is not None)
    recall = bootstrap("return_rank_coverage", recall20, recall50) if (
        len(recall20) == len(recall50) == len(days)
    ) else bootstrap("return_rank_coverage", ())
    if recall.confidence_lower is None or recall.confidence_lower < 0.95:
        failures.append("top20_coverage_not_proven")
    if recall.paired_metric_confidence_lower is None or recall.paired_metric_confidence_lower < 0.90:
        failures.append("top50_coverage_not_proven")
    years = tuple(
        _segment(year, tuple(pair for pair in pairs if pair[0].trade_date.year == year))
        for year in sorted({day.trade_date.year for day in days})
    )
    regimes = tuple(_segment(key, tuple(pair for pair in pairs if pair[0].regime == key)) for key in (-1, 0, 1))
    if any(segment.days < MINIMUM_REGIME_DAYS for segment in regimes):
        failures.append("regime_days_insufficient")
    risk, baseline = _risk(days), _risk(control)
    for key, value, old in (
        ("close_loss_rate", risk.loss_rate, baseline.loss_rate),
        ("turnover", risk.turnover, baseline.turnover),
        ("drawdown", risk.max_drawdown_pct, baseline.max_drawdown_pct),
    ):
        if _worsened(value, old):
            failures.append(f"{key}_noninferiority_unproven")
    return _InferenceInputs(name, len(days), hits, tuple(costs), recall, risk, baseline, years, regimes, tuple(failures))


def EvaluateStudyFamily(
    identity: str, strategy: Strategy, control: tuple[SelectionDay, ...],
    candidates: tuple[tuple[str, tuple[SelectionDay, ...]], ...], *, check: Callable[[], None],
) -> tuple[StudyInference, ...]:
    """Compare the entire preregistered family on identical days. Missing candidates keep a Holm slot."""
    family = tuple(name for name, _ in candidates)
    if (
        not identity or len(set(family)) != len(family) or not all(family)
        or (strategy is not Strategy.TOMORROW and strategy is not Strategy.D25)
    ):
        raise ValueError("study_inference_family_invalid")
    check()
    _validate(control)
    for _, days in candidates:
        check()
        _validate(days)
        if days and (
            len(days) != len(control)
            or any(
                a.trade_date != b.trade_date or a.regime != b.regime or a.benchmark_pct != b.benchmark_pct
                for a, b in zip(days, control, strict=True)
            )
        ):
            raise ValueError("study_inference_pair_mismatch")
    reports = tuple(_measure(identity, strategy, name, control, days, check) for name, days in candidates)
    holm = FixedFamilyHolm({item.candidate_id: item.joint_p_value for item in reports}, family=family, alpha=0.05)
    by_id = {result.challenger_id: result for result in holm}
    results = []
    for item in reports:
        correction = by_id[item.candidate_id]
        failures = item.failures if correction.rejected_null else (*item.failures, "holm_not_rejected")
        results.append(StudyInference(
            item.candidate_id, item.days, item.hit_rate, item.costs, item.recall, item.risk,
            item.control_risk, item.years, item.regimes, failures, correction,
        ))
    check()
    return tuple(results)
