"""Measure the extra prior-session requirement against sealed production sample keys."""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from datetime import date
from itertools import groupby

from trader.infra.sqlite_codec import DecodeDate, EncodeDate
from trader.infra.sqlite_connection import SQLiteConnection
from trader.training.domain.production_diagnostic_dates import ProductionDiagnosticDatePlan
from trader.training.infra.d25.contracts import StandardD25Profile
from trader.training.infra.d25.probability_model import D25ProbabilityModel
from trader.training.infra.history.aligned_training_rows import AlignTrainingRows
from trader.training.infra.history.history_training_input import SQLiteHistoryTrainingInputSnapshot
from trader.training.infra.sample_schema import D25_HIT_COLUMN


class HistoryCoverageError(ValueError):
    """A fixed public reason for rejecting a sealed sample comparison."""


@dataclass(slots=True)
class _Counts:
    rows: int = 0
    labeled: int = 0
    hits: int = 0

    def add(self, label: int | None) -> None:
        self.rows += 1
        self.labeled += label is not None
        self.hits += label == 1

    def include(self, other: _Counts) -> None:
        self.rows += other.rows
        self.labeled += other.labeled
        self.hits += other.hits

    def passes(self, minimum: int) -> bool:
        return self.labeled >= minimum and 0 < self.hits < self.labeled

    def report(self) -> dict[str, int]:
        return {"rows": self.rows, "labeled": self.labeled, "hits": self.hits}


@dataclass(slots=True)
class _Window:
    original: _Counts = field(default_factory=_Counts)
    upper: _Counts = field(default_factory=_Counts)
    lower: _Counts = field(default_factory=_Counts)

    def include(self, other: _Window) -> None:
        self.original.include(other.original)
        self.upper.include(other.upper)
        self.lower.include(other.lower)


@dataclass(frozen=True)
class _Day:
    day: date
    partition: str
    groups: dict[str, _Window]


def _check_extra_days(
    history: SQLiteHistoryTrainingInputSnapshot, positions: dict[date, int],
    pending: dict[tuple[date, str], tuple[_Window, int | None]], check: Callable[[], None],
) -> None:
    # The published reader scans complete intervals, rejecting any omitted open
    # date inside a scan. Never carry a price across the space between two runs.
    ordered = sorted({day for day, _ in pending})
    for _, run in groupby(enumerate(ordered), lambda pair: positions[pair[1]] - pair[0]):
        dates = frozenset(day for _, day in run)
        check()
        for row in history.iter_training_rows(dates, lambda _: check()):
            entry = pending.pop((row.trade_date, row.code), None)
            if entry is None:
                continue
            window, label = entry
            # Use production alignment with no seed. A positive suspended close
            # is sufficient on its own. Invalid trading cells cannot be carried.
            aligned, = AlignTrainingRows((row,), (row.trade_date,))
            if aligned.point is not None:
                window.lower.add(label)
                window.upper.add(label)
            elif row.cell_status in {"supplier_marked_suspended", "tencent_inferred_suspended", "unknown_missing"}:
                window.upper.add(label)
    for window, label in pending.values():
        window.upper.add(label)


def _read_days(
    connection: SQLiteConnection, history: SQLiteHistoryTrainingInputSnapshot,
    plan: ProductionDiagnosticDatePlan, prior: int, *, already_prior: bool, check: Callable[[], None],
) -> tuple[_Day, ...]:
    snapshot = history.snapshot
    calendar = snapshot.calendar.open_dates
    positions = {day: i for i, day in enumerate(calendar)}
    listings = {code: (start, end) for code, start, end in snapshot.listing_intervals}
    industries = {member.code: member.reference.industry_id for member in snapshot.industry_snapshot.members}
    expected = tuple(
        (day, name) for name, dates in (
            ("training", plan.fitting_dates), ("early_stopping", plan.early_stopping_dates),
            ("calibration", plan.calibration_dates), ("validation", plan.validation_dates),
        ) for day in dates
    )
    observed = tuple((DecodeDate(day), name) for day, name in connection.run(
        "SELECT trade_date,split_name FROM sample_split_dates ORDER BY trade_date"
    ))
    original_prior = prior if already_prior else prior - 1
    if observed != expected or positions.get(expected[0][0], -1) < original_prior:
        raise HistoryCoverageError("sealed_sample_calendar_mismatch")

    days: list[_Day] = []
    previous: dict[str, int] = {}
    pending: dict[tuple[date, str], tuple[_Window, int | None]] = {}
    for day, partition in expected:
        check()
        position = positions[day]
        extra = calendar[position - prior] if position >= prior else None
        groups: dict[str, _Window] = defaultdict(_Window)
        for code, industry, label in connection.run(
            f"SELECT code,industry,{D25_HIT_COLUMN} FROM samples WHERE trade_date=? ORDER BY code",
            (EncodeDate(day),),
        ):
            if code not in listings or industry != industries.get(code) or label not in (0, 1, None):
                raise HistoryCoverageError("sealed_sample_membership_mismatch")
            start, end = listings[code]
            if start > calendar[position - prior + 1] or (end is not None and day >= end):
                raise HistoryCoverageError("sealed_sample_listing_mismatch")
            group = groups[industry]
            group.original.add(label)
            last = previous.get(code)
            previous[code] = position
            if extra is None or start > extra:
                if already_prior:
                    raise HistoryCoverageError("sealed_sequence_window_mismatch")
                continue
            # Today's sealed sample proves [T-N+1, T]. A prior sample ending in
            # [T-N, T-1] covers T-N, even across embargoes and pending labels.
            if already_prior or last is not None and last >= position - prior:
                group.upper.add(label)
                group.lower.add(label)
            else:
                pending[extra, code] = (group, label)
        days.append(_Day(day, partition, groups))

    # In particular, the first fit date has no earlier sample. A valid direct
    # observation proves the extra day. An unresolved carry stays between bounds.
    _check_extra_days(history, positions, pending, check)
    return tuple(days)


def _industry_totals(days: Iterable[_Day]) -> dict[str, _Window]:
    totals: dict[str, _Window] = defaultdict(_Window)
    for day in days:
        for industry, group in day.groups.items():
            totals[industry].include(group)
    return totals


def _partition(
    days: tuple[_Day, ...], original: set[str], lower: set[str], upper: set[str],
) -> tuple[_Counts, _Counts, dict[str, object]]:
    all_rows = _Window()
    covered = _Window()
    smaller = uncertain = 0
    missing: list[str] = []
    possible_missing: list[str] = []
    for day in days:
        full = _Window()
        kept = _Window()
        for key, group in day.groups.items():
            full.include(group)
            if key in original:
                kept.original.include(group.original)
            if key in lower:
                kept.lower.include(group.lower)
            if key in upper:
                kept.upper.include(group.upper)
        if not kept.original.labeled:
            raise HistoryCoverageError("sealed_sample_covered_day_missing")
        smaller += full.original.labeled != full.upper.labeled
        uncertain += full.upper.labeled != full.lower.labeled
        if not kept.upper.labeled:
            missing.append(day.day.isoformat())
        if not kept.lower.labeled:
            possible_missing.append(day.day.isoformat())
        all_rows.include(full)
        covered.include(kept)
    return all_rows.original, covered.original, {
        "days": len(days), "start": days[0].day.isoformat(), "end": days[-1].day.isoformat(),
        "all": all_rows.original.report(), "covered": covered.original.report(),
        "prior_upper": all_rows.upper.report(), "prior_lower": all_rows.lower.report(),
        "covered_upper": covered.upper.report(), "covered_lower": covered.lower.report(),
        "smaller_labeled_days": smaller, "uncertain_labeled_days": uncertain,
        "missing_days_upper": missing, "missing_days_lower": possible_missing,
    }


def _coverage(
    days: tuple[_Day, ...], model: D25ProbabilityModel, minimum: int | None,
) -> dict[str, object]:
    training = _industry_totals(day for day in days if day.partition == "training")
    validation = _industry_totals(day for day in days if day.partition == "validation")
    keys = {key for day in days for key in day.groups}
    published = {name for name, _ in model.industry_models}
    if model.profile == "v3":
        if minimum is not None or published != {""}:
            raise HistoryCoverageError("sealed_sample_market_model_mismatch")
        original = lower = upper = keys
    else:
        if minimum is None or minimum < 1:
            raise HistoryCoverageError("sealed_sample_threshold_missing")
        original = {key for key, group in training.items() if group.original.passes(minimum)}
        lower = {key for key, group in training.items() if group.lower.passes(minimum)}
        upper = {key for key, group in training.items() if group.upper.passes(minimum)}
        if original != published:
            raise HistoryCoverageError("sealed_sample_industry_models_mismatch")
    observed = model.assessment
    partitions = {}
    for name in ("training", "early_stopping", "calibration", "validation"):
        period = tuple(day for day in days if day.partition == name)
        if not period:
            continue
        totals, covered, partitions[name] = _partition(period, original, lower, upper)
        if name == "training" and (covered.labeled, covered.hits) != (
            observed.training_rows, observed.training_positive_rows,
        ):
            raise HistoryCoverageError("sealed_sample_training_mismatch")
        if name == "calibration" and (covered.labeled, covered.hits) != (
            model.calibration.rows, model.calibration.positive_rows,
        ):
            raise HistoryCoverageError("sealed_sample_calibration_mismatch")
        if name == "validation" and (totals.rows, totals.labeled, covered.labeled, covered.hits) != (
            observed.sample_rows, observed.labeled_rows, observed.scored_rows, observed.positive_rows,
        ):
            raise HistoryCoverageError("sealed_sample_validation_mismatch")
    return {
        "minimum_industry_rows": minimum, "industry_count": len(keys),
        "covered_industries": len(original), "lost_industries": sorted(original - upper),
        "uncertain_industries": sorted(upper - lower), "partitions": partitions,
        "industries": [{
            "industry": k, "covered": k in original, "training": training[k].original.report(),
            "training_upper": training[k].upper.report(), "training_lower": training[k].lower.report(),
            "validation": validation[k].original.report(),
        } for k in sorted(keys)],
    }


def HistoryWindowCoverage(
    connection: SQLiteConnection, history: SQLiteHistoryTrainingInputSnapshot, plan: ProductionDiagnosticDatePlan,
    model: D25ProbabilityModel, minimum: int | None, check: Callable[[], None],
) -> dict[str, object]:
    """Bound sample and industry eligibility only. No altered features or predictions are inferred."""
    contract = StandardD25Profile(model.profile)
    days = _read_days(
        connection, history, plan, contract.history_sessions, already_prior=model.profile == "v5", check=check,
    )
    return _coverage(days, model, minimum)


__all__ = ["HistoryCoverageError", "HistoryWindowCoverage"]
