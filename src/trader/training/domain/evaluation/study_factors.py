"""Point-in-time, bounded-width candidate factors and the production formula audit."""

from __future__ import annotations

import math
from collections import defaultdict
from collections.abc import Callable
from dataclasses import dataclass
from statistics import fmean, pstdev

from trader.recommendation.domain.market.factors import (
    PRODUCTION_FACTOR_IDS,
    AverageRankPercentiles,
    PercentileReference,
)
from trader.recommendation.domain.market.feature_schema import FEATURE_SCHEMA_NAMES
from trader.training.domain.evaluation.study_factor_values import DAILY_FORMULAS, DailyFormula
from trader.training.domain.evaluation.study_inputs import StudySecurity

_Rows = tuple[StudySecurity, ...]
_Column = tuple[float | None, ...]
_Groups = tuple[tuple[int, ...], ...]


@dataclass(frozen=True, slots=True)
class StudyFactor:
    name: str
    family: str
    sessions: int
    compute: Callable[[_Rows], _Column]

    @property
    def uses_eligible_context(self) -> bool:
        return self.family == "market" or self.family == "industry" and not self.name.startswith("industry_member_")


def _column(formula: DailyFormula) -> Callable[[_Rows], _Column]:
    return lambda rows: tuple(formula.value(row) for row in rows)


def _formula(name: str) -> DailyFormula:
    return next(item for item in DAILY_FORMULAS if item.name == name)


def _industries(rows: _Rows) -> _Groups:
    groups: defaultdict[str, list[int]] = defaultdict(list)
    for index, row in enumerate(rows):
        if row.industry and row.industry.strip():
            groups[row.industry].append(index)
    return tuple(tuple(members) for members in groups.values())


def _known(values: _Column) -> tuple[float, ...]:
    return tuple(value for value in values if value is not None and math.isfinite(value))


def _members(values: _Column, indices: tuple[int, ...]) -> tuple[float, ...]:
    return _known(tuple(values[index] for index in indices))


def _broadcast(values: _Column, groups: _Groups, statistic: Callable[[tuple[float, ...]], float]) -> _Column:
    result: list[float | None] = [None] * len(values)
    for indices in groups:
        available = _members(values, indices)
        if available:
            aggregate = statistic(available)
            for index in indices:
                result[index] = aggregate
    return tuple(result)


def _rank(values: _Column, groups: _Groups, *, winsor: bool = False) -> _Column:
    result: list[float | None] = [None] * len(values)
    for indices in groups:
        positions = tuple(i for i in indices if values[i] is not None)
        valid = _members(values, positions)
        if winsor:
            reference = PercentileReference(valid)
            ranks = tuple(reference.rank(value) * 100 for value in valid)
        else:
            ranks = AverageRankPercentiles(valid, scale=100)
        for index, score in zip(positions, ranks, strict=True):
            result[index] = score
    return tuple(result)


def _difference(values: _Column, references: _Column) -> _Column:
    return tuple(
        value - reference if value is not None and reference is not None else None
        for value, reference in zip(values, references, strict=True)
    )


def _breadth(values: tuple[float, ...]) -> float:
    return 100 * sum(value > 0 for value in values) / len(values)


def _industry_strength(values: _Column, groups: _Groups) -> _Column:
    means = tuple(fmean(valid) if (valid := _members(values, group)) else None for group in groups)
    ranks = _rank(means, (tuple(range(len(means))),), winsor=True)
    result: list[float | None] = [None] * len(values)
    for group, rank in zip(groups, ranks, strict=True):
        for index in group:
            result[index] = rank
    return tuple(result)


def _industry_rank_change(rows: _Rows) -> _Column:
    # Both ranks use the same as-of constituents, restricted to paired observations.
    current = tuple(row.change_pct for row in rows)
    previous = tuple(
        (point.raw_close_price / point.raw_preclose - 1) * 100
        if len(row.history) >= 2 and (point := row.history[-2]) and point.raw_close_price and point.raw_preclose
        else None
        for row in rows
    )
    paired = tuple(tuple(i for i in group if previous[i] is not None and current[i] is not None)
                   for group in _industries(rows))
    return _difference(_industry_strength(current, paired), _industry_strength(previous, paired))


def _industry_amount(rows: _Rows, *, growth: bool) -> _Column:
    values = _column(DailyFormula("amount", "industry", 1, lambda w: w.amount()))(rows)
    result: list[float | None] = [None] * len(rows)
    prior = _column(DailyFormula("prior_amount", "industry", 6, lambda w: w.amount(5)))(rows) if growth else ()
    total = sum(_known(values))
    for indices in _industries(rows):
        selected = tuple(i for i in indices if values[i] is not None and (not growth or prior[i] is not None))
        baseline = sum(_members(prior, selected)) if growth else total
        if selected and baseline > 0:
            ratio = sum(_members(values, selected)) / baseline
            for index in indices:
                result[index] = 100 * (ratio - int(growth))
    return tuple(result)


def _leader_spread(rows: _Rows) -> _Column:
    values = tuple(row.change_pct for row in rows)
    groups = tuple(group for group in _industries(rows) if len(_members(values, group)) > 1)
    return _broadcast(values, groups, lambda valid: max(valid) - (sum(valid) - max(valid)) / (len(valid) - 1))


def _relative(horizon: int, mode: str) -> Callable[[_Rows], _Column]:
    calculate = _column(_formula(f"return_{horizon}d"))

    def compute(rows: _Rows) -> _Column:
        values = calculate(rows)
        if mode == "industry_residual":
            return _difference(values, _broadcast(values, _industries(rows), fmean))
        global_mean = _broadcast(values, (tuple(range(len(rows))),), fmean)
        if mode == "market_residual":
            return _difference(values, global_mean)
        return _difference(_broadcast(values, _industries(rows), fmean), global_mean)

    return compute


def _market(
    values: Callable[[_Rows], _Column], statistic: Callable[[tuple[float, ...]], float],
) -> Callable[[_Rows], _Column]:
    return lambda rows: _broadcast(values(rows), (tuple(range(len(rows))),), statistic)


def _limit_statistic(values: _Column, groups: _Groups, *, count: bool = False) -> _Column:
    # Missing limit rules neither count as no limit-up nor shrink a reported
    # market or industry denominator to a subset with more favorable coverage.
    complete = tuple(group for group in groups if all(values[index] is not None for index in group))
    return _broadcast(values, complete, sum if count else _breadth)


def _cross_section() -> tuple[StudyFactor, ...]:
    def changes(rows: _Rows) -> _Column:
        return tuple(row.change_pct for row in rows)

    def board_strength(rows: _Rows) -> _Column:
        groups: defaultdict[str, list[int]] = defaultdict(list)
        for index, row in enumerate(rows):
            groups[row.board.value].append(index)
        return _rank(_column(_formula("return_5d"))(rows), tuple(map(tuple, groups.values())), winsor=True)

    limits = _column(DailyFormula("limit_up", "strength", 1, lambda w: w.limit_up()))
    limit_down = _column(DailyFormula("limit_down", "strength", 1, lambda w: w.limit_down()))
    amounts = _column(DailyFormula("amount", "liquidity", 1, lambda w: w.amount()))
    growth = _column(DailyFormula("amount_change", "liquidity", 2, lambda w: (w.amount_ratio(1) - 1) * 100))
    return (
        *(StudyFactor(f"industry_relative_{n}d", "industry", n + 1, _relative(n, "industry_relative"))
          for n in (1, 3, 5, 10, 20)),
        StudyFactor("industry_breadth", "industry", 1, lambda rows: _broadcast(changes(rows), _industries(rows), _breadth)),
        StudyFactor("industry_limit_up_count", "industry", 1, lambda rows: _limit_statistic(
            limits(rows), _industries(rows), count=True
        )),
        StudyFactor("industry_limit_up_pct", "industry", 1, lambda rows: _limit_statistic(limits(rows), _industries(rows))),
        StudyFactor("industry_amount_share", "industry", 1, lambda rows: _industry_amount(rows, growth=False)),
        StudyFactor("industry_amount_growth_5d", "industry", 6, lambda rows: _industry_amount(rows, growth=True)),
        StudyFactor("industry_strength", "industry", 1, lambda rows: _industry_strength(changes(rows), _industries(rows))),
        StudyFactor("industry_rank_change", "industry", 2, _industry_rank_change),
        StudyFactor("industry_member_return_rank", "industry", 1, lambda rows: _rank(changes(rows), _industries(rows))),
        StudyFactor("industry_member_amount_rank", "industry", 1, lambda rows: _rank(amounts(rows), _industries(rows))),
        *(StudyFactor(f"market_return_{n}d", "market", n + 1, _market(_column(_formula(f"return_{n}d")), fmean))
          for n in (1, 3, 5, 20)),
        StudyFactor("market_breadth", "market", 1, _market(changes, _breadth)),
        StudyFactor("market_advances", "market", 1, _market(changes, lambda v: sum(x > 0 for x in v))),
        StudyFactor("market_declines", "market", 1, _market(changes, lambda v: sum(x < 0 for x in v))),
        StudyFactor("market_dispersion", "market", 1, _market(changes, pstdev)),
        StudyFactor("market_limit_up_pct", "market", 1, lambda rows: _limit_statistic(
            limits(rows), (tuple(range(len(rows))),)
        )),
        StudyFactor("market_limit_down_pct", "market", 1, lambda rows: _limit_statistic(
            limit_down(rows), (tuple(range(len(rows))),)
        )),
        StudyFactor("market_amount_growth", "market", 2, _market(growth, fmean)),
        StudyFactor("market_volatility_20d", "market", 22, _market(_column(_formula("volatility_20d")), fmean)),
        *(StudyFactor(f"{source}_residual_{n}d", "relative", n + 1, _relative(n, source + "_residual"))
          for source in ("market", "industry") for n in (1, 5, 10, 20)),
        StudyFactor("industry_leader_spread", "relative", 1, _leader_spread),
        StudyFactor("relative_strength_5d", "relative", 6, board_strength),
    )


STUDY_FACTORS = (
    *(StudyFactor(item.name, item.family, item.sessions, _column(item)) for item in DAILY_FORMULAS),
    *_cross_section(),
)
STUDY_FACTOR_NAMES = tuple(item.name for item in STUDY_FACTORS)


@dataclass(frozen=True, slots=True)
class ProductionFactorAudit:
    name: str
    disposition: str


def AuditProductionFactors() -> tuple[ProductionFactorAudit, ...]:
    """Check the exact production index enforced by strategy settings against the raw feature schema."""
    if len(PRODUCTION_FACTOR_IDS) != 80 or not PRODUCTION_FACTOR_IDS.issubset(FEATURE_SCHEMA_NAMES):
        raise ValueError("production_factor_index_mismatch")
    audit = []
    for name in sorted(PRODUCTION_FACTOR_IDS):
        if name in STUDY_FACTOR_NAMES:
            disposition = "daily_formula"
        elif name.startswith("tail_"):
            disposition = "requires_minute_evidence"
        elif name.startswith("qfq_return_"):
            disposition = "decimal_equivalent_of_percentage_return"
        else:
            disposition = "outside_candidate_set"
        audit.append(ProductionFactorAudit(name, disposition))
    return tuple(audit)


def ComputeStudyFactors(
    rows: _Rows, names: tuple[str, ...], *, positions: tuple[int, ...] | None = None,
) -> tuple[_Column, ...]:
    """Return rows in requested order. Only environmental context precedes the heat filter."""
    if not 1 <= len(names) <= 4 or len(set(names)) != len(names) or not set(names).issubset(STUDY_FACTOR_NAMES):
        raise ValueError("study_factor_batch_invalid")
    if len({row.code for row in rows}) != len(rows):
        raise ValueError("study_factor_duplicate_security")
    dates = {row.history[-1].trade_date for row in rows if row.history[-1] is not None}
    if len(dates) > 1:
        raise ValueError("study_factor_signal_mismatch")
    if positions is not None and (
        len(set(positions)) != len(positions) or any(type(i) is not int or not 0 <= i < len(rows) for i in positions)
    ):
        raise ValueError("study_factor_positions_invalid")
    retained = rows if positions is None else tuple(rows[i] for i in positions)
    columns = []
    for name in names:
        factor = STUDY_FACTORS[STUDY_FACTOR_NAMES.index(name)]
        if positions is not None and factor.uses_eligible_context:
            full = factor.compute(rows)
            columns.append(tuple(full[i] for i in positions))
        else:
            columns.append(factor.compute(retained))
    return tuple(zip(*columns, strict=True))


__all__ = [
    "STUDY_FACTORS",
    "STUDY_FACTOR_NAMES",
    "AuditProductionFactors",
    "ComputeStudyFactors",
    "ProductionFactorAudit",
    "StudyFactor",
]
