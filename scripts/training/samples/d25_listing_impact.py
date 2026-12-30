"""Isolate the extra listing session on the original D25 validation cross-sections."""

from __future__ import annotations

from collections import Counter
from collections.abc import Callable, Iterable, Iterator
from dataclasses import dataclass
from datetime import date
from itertools import chain, groupby
from math import fsum, isfinite
from typing import TYPE_CHECKING

from scripts.training.samples.d25_history_coverage import HistoryCoverageError
from scripts.training.samples.v5_samples import V5_SAMPLE_LAYOUT
from trader.download.domain.history_revision import HistoryTrainingRow
from trader.infra.sqlite_codec import DecodeDate, EncodeDate
from trader.infra.sqlite_connection import SQLiteConnection
from trader.recommendation.domain.market.feature_contracts import DecimalReturn
from trader.training.domain.evaluation.research_identity import CanonicalResearchHash
from trader.training.infra.d25.contracts import D25ProfileForFeatures
from trader.training.infra.history.aligned_training_rows import AlignTrainingRows
from trader.training.infra.history.history_training_input import HistoryTrainingInputError
from trader.training.infra.model_bundles.contracts import TrainedProfileContract
from trader.training.infra.sample_builder import ResidualizeSampleDay, TrainingHistorySourcePort
from trader.training.infra.sample_schema import D25_CLASS_COLUMN

if TYPE_CHECKING:
    from trader.training.infra.d25.probability_model import D25ProbabilityModel

_Vector = tuple[float, ...]
_Closes = dict[tuple[date, str], float]
_SEED_LIMITS = (2, 20)


@dataclass(frozen=True, slots=True)
class _Sample:
    code: str
    board: str
    industry: str
    amount: float
    features: _Vector
    label: int | None
    covered: bool
    short: bool


@dataclass(frozen=True, slots=True)
class _Day:
    day: date
    samples: tuple[_Sample, ...]
    anchors: tuple[date, ...]


def _validation_days(
    connection: SQLiteConnection, history: TrainingHistorySourcePort, model: D25ProbabilityModel,
    check: Callable[[], None],
) -> tuple[_Day, ...]:
    assessment = model.assessment
    dates = tuple(DecodeDate(row[0]) for row in connection.run(
        "SELECT trade_date FROM sample_split_dates WHERE split_name='validation' ORDER BY trade_date"
    ))
    if (
        not dates or dates != assessment.validation_dates or dates != assessment.scored_dates
        or assessment.unavailable_reason is not None
    ):
        raise HistoryCoverageError("listing_validation_dates_mismatch")
    profile = D25ProfileForFeatures(model.profile, model.features)
    snapshot = history.snapshot
    calendar = snapshot.calendar.open_dates
    listings = {code: (start, end) for code, start, end in snapshot.listing_intervals}
    industries = {member.code: member.reference.industry_id for member in snapshot.industry_snapshot.members}
    covered = {key for key, _ in model.industry_models}
    if (model.profile == "v3" and covered != {""}) or not covered:
        raise HistoryCoverageError("listing_models_mismatch")
    width = V5_SAMPLE_LAYOUT.auxiliary if model.profile == "v5" else len(model.features)
    if width != 2 + len(profile.momentum_horizons) + len(profile.market_state_momentum_horizons):
        raise HistoryCoverageError("listing_feature_width_mismatch")
    columns = ",".join(model.features[:width])
    query = (
        f"SELECT code,board,industry,avg_amount_20d,{columns},{D25_CLASS_COLUMN} "
        "FROM samples WHERE trade_date=? ORDER BY code"
    )
    days: list[_Day] = []
    for day in dates:
        check()
        position = calendar.index(day)
        if position < profile.history_sessions:
            raise HistoryCoverageError("listing_calendar_too_short")
        extra = position - profile.history_sessions
        samples: list[_Sample] = []
        for values in connection.run(query, (EncodeDate(day),)):
            code, board, industry, amount = values[:4]
            label = values[-1]
            if (
                code not in listings or industry != industries.get(code) or label not in (None, 0, 1, 2)
                or board not in ("main", "chinext", "star") or not isfinite(amount) or amount <= 0
                or not all(map(isfinite, values[4:-1]))
            ):
                raise HistoryCoverageError("listing_member_mismatch")
            start, end = listings[code]
            short = start > calendar[extra]
            if (
                start > calendar[extra + 1] or (end is not None and day >= end)
                or (model.profile == "v5" and short)
            ):
                raise HistoryCoverageError("listing_interval_mismatch")
            samples.append(_Sample(
                code, board, industry, amount, tuple(values[4:-1]), label,
                model.profile == "v3" or industry in covered, short,
            ))
        if not any(row.covered and row.label is not None for row in samples):
            raise HistoryCoverageError("listing_scored_day_missing")
        # Equal validation totals can conceal a shift of pending labels across industries or days.
        counts = Counter((row.industry, "rows") for row in samples)
        counts.update((row.industry, D25_CLASS_COLUMN) for row in samples if row.label is not None)
        statistics = {
            (industry, target): total for industry, target, total in connection.run(
                "SELECT industry,target,sample_count FROM sample_statistics WHERE trade_date=?", (EncodeDate(day),),
            )
        }
        if dict(counts) != statistics:
            raise HistoryCoverageError("listing_day_statistics_mismatch")
        anchors: tuple[date, ...] = ()
        if any(row.short for row in samples):
            anchors = tuple(calendar[position - h] for h in (5, *profile.momentum_horizons))
        days.append(_Day(day, tuple(samples), anchors))
    rows = tuple(row for group in days for row in group.samples)
    if (
        len(rows) != assessment.sample_rows
        or sum(row.label is not None for row in rows) != assessment.labeled_rows
        or sum(row.covered and row.label is not None for row in rows) != assessment.scored_rows
        or sum(row.covered and row.label == 2 for row in rows) != assessment.positive_rows
    ):
        raise HistoryCoverageError("listing_population_mismatch")
    return tuple(days)


@dataclass(frozen=True, slots=True)
class _Prices:
    closes: _Closes
    initial_gaps: tuple[str, ...]
    unresolved: tuple[str, ...]
    prefix_dates: int


def _runs(requested: set[date], positions: dict[date, int]) -> Iterator[tuple[date, ...]]:
    for _, run in groupby(enumerate(sorted(requested)), lambda pair: positions[pair[1]] - pair[0]):
        yield tuple(day for _, day in run)


def _market_rows(
    history: TrainingHistorySourcePort, dates: tuple[date, ...], check: Callable[[], None],
    status: dict[tuple[date, str], str],
) -> Iterator[HistoryTrainingRow]:
    expected = iter(dates)
    previous = None
    check()
    for row in history.iter_training_rows(frozenset(dates), lambda _: check()):
        if row.trade_date != previous:
            if row.trade_date != next(expected, None):
                raise HistoryCoverageError("listing_market_day_missing")
            previous = row.trade_date
        key = row.trade_date, row.code
        if key in status:
            status[key] = row.cell_status or "unspecified"
        yield row
    if next(expected, None) is not None:
        raise HistoryCoverageError("listing_market_day_missing")


def _seed_rows(
    history: TrainingHistorySourcePort, windows: dict[date, tuple[date, ...]], codes: set[str],
    positions: dict[date, int], check: Callable[[], None],
) -> Iterator[HistoryTrainingRow]:
    # Read overlapping intervals once, but align each anchor inside its own budget.
    for dates in _runs(set(chain.from_iterable(windows.values())), positions):
        observations: dict[date, list[HistoryTrainingRow]] = {}
        for row in _market_rows(history, dates, check, {}):
            # Keep a real market row even on a day with no observations for the requested stocks.
            if row.code in codes or row.trade_date not in observations:
                observations.setdefault(row.trade_date, []).append(row)
        for anchor in dates:
            if anchor not in windows:
                continue
            check()
            window = windows[anchor]
            rows = chain.from_iterable(observations[day] for day in window)
            yield from AlignTrainingRows(rows, window, history.snapshot.listing_intervals, start=anchor)


def _read_closes(
    history: TrainingHistorySourcePort, days: tuple[_Day, ...], check: Callable[[], None],
) -> _Prices:
    """Seed only missing leading valuations and only through contiguous published sessions."""
    calendar = history.snapshot.calendar.open_dates
    positions = {day: i for i, day in enumerate(calendar)}
    needed = {anchor for group in days for anchor in group.anchors}
    missing = {(anchor, row.code): "absent" for group in days for anchor in group.anchors for row in group.samples}
    closes: _Closes = {}
    for dates in _runs(needed, positions):
        rows = _market_rows(history, dates, check, missing)
        for row in AlignTrainingRows(rows, dates, history.snapshot.listing_intervals):
            key = row.trade_date, row.code
            if key in missing and row.point is not None and row.point.qfq_close_price is not None:
                closes[key] = row.point.qfq_close_price
                del missing[key]
    initial = tuple(missing.values())
    prefix: set[date] = set()
    for limit in _SEED_LIMITS:
        retry = {
            key for key, kind in missing.items()
            if kind in ("absent", "unknown_missing", "tencent_inferred_suspended", "supplier_marked_suspended")
        }
        if not retry:
            break
        windows = {
            anchor: calendar[max(0, positions[anchor] - limit):positions[anchor] + 1]
            for anchor in {day for day, _ in retry}
        }
        prefix.update(set(chain.from_iterable(windows.values())) - needed)
        for row in _seed_rows(history, windows, {code for _, code in retry}, positions, check):
            key = row.trade_date, row.code
            if key in retry and row.point is not None and row.point.qfq_close_price is not None:
                closes[key] = row.point.qfq_close_price
                del missing[key]
    return _Prices(closes, initial, tuple(missing.values()), len(prefix))


def _momentum(code: str, anchors: tuple[date, ...], closes: _Closes) -> _Vector:
    recent = closes.get((anchors[0], code))
    values: list[float] = []
    for day in anchors[1:]:
        value = DecimalReturn(recent, closes.get((day, code)))
        if value is None:
            raise HistoryCoverageError("listing_momentum_anchor_missing")
        values.append(value)
    return tuple(values)


def _rebuild(
    rows: tuple[_Sample, ...], raw: dict[str, _Vector], profile: TrainedProfileContract,
) -> tuple[_Vector, ...]:
    if not rows:
        return ()
    momenta = tuple(raw[row.code] for row in rows)
    residuals = ResidualizeSampleDay(
        momenta, tuple(row.board for row in rows), tuple(row.industry for row in rows),
        tuple(row.amount for row in rows),
    )
    offsets = tuple(profile.momentum_horizons.index(h) for h in profile.market_state_momentum_horizons)
    market = tuple(fsum(values[offset] for values in momenta) / len(rows) for offset in offsets)
    return tuple((*row.features[:2], *(column[i] for column in residuals), *market) for i, row in enumerate(rows))


def _counts(rows: Iterable[_Sample]) -> dict[str, int]:
    labels = tuple(row.label for row in rows)
    return {"rows": len(labels), "labeled": len(labels) - labels.count(None), "hits": labels.count(2)}


def _membership(day: _Day) -> dict[str, object]:
    retained = tuple(row for row in day.samples if not row.short)
    removed = tuple(row for row in day.samples if row.short)
    affected = {row.industry for row in removed}
    members = CanonicalResearchHash((day.day, tuple(row.code for row in retained)))
    facts = CanonicalResearchHash((members, tuple(
        (row.board, row.industry, row.amount, row.features[:2], row.label) for row in retained
    )))
    return {
        "trade_date": day.day.isoformat(), "before": _counts(day.samples), "after": _counts(retained),
        "removed": _counts(removed), "removed_uncovered": _counts(row for row in removed if not row.covered),
        "removed_industries": [
            {"industry": key, "covered": any(row.covered and row.industry == key for row in removed),
             **_counts(row for row in removed if row.industry == key)}
            for key in sorted(affected)
        ],
        "uncovered": _counts(row for row in day.samples if not row.covered),
        "members_hash": members, "facts_hash": facts,
    }


def _impact(day: _Day, closes: _Closes, profile: TrainedProfileContract) -> dict[str, object]:
    retained = tuple(row for row in day.samples if not row.short)
    affected = {row.industry for row in day.samples if row.short}
    if affected:
        raw = {row.code: _momentum(row.code, day.anchors, closes) for row in day.samples}
        original = _rebuild(day.samples, raw, profile)
        if original != tuple(row.features for row in day.samples):
            raise HistoryCoverageError("listing_original_features_mismatch")
        rebuilt = _rebuild(retained, raw, profile)
    else:
        rebuilt = tuple(row.features for row in retained)
    residual_end = 2 + len(profile.momentum_horizons)
    residual_changed = uncovered_changed = other_industry_changed = market_changed = 0
    max_residual = max_market = 0.0
    for row, features in zip(retained, rebuilt, strict=True):
        changes = tuple(abs(a - b) for a, b in zip(row.features, features, strict=True))
        if not all(map(isfinite, changes)):
            raise HistoryCoverageError("listing_nonfinite_delta")
        residual = max(changes[2:residual_end])
        market = max(changes[residual_end:], default=0.0)
        residual_changed += residual > 0
        uncovered_changed += not row.covered and residual > 0
        other_industry_changed += row.industry not in affected and residual > 0
        market_changed += market > 0
        max_residual = max(max_residual, residual)
        max_market = max(max_market, market)
    # Hash the ordered full population before industry-model filtering. V5 contributes only its auxiliary columns.
    membership = _membership(day)
    return {
        **membership,
        "residual_changed": residual_changed, "uncovered_residual_changed": uncovered_changed,
        "other_industry_residual_changed": other_industry_changed,
        "max_residual_delta": max_residual if retained else None,
        "market_changed": market_changed if profile.market_state_momentum_horizons else None,
        "max_market_delta": max_market if retained and profile.market_state_momentum_horizons else None,
        "features_hash": CanonicalResearchHash((membership["facts_hash"], rebuilt)),
    }


class ListingEvidenceError(HistoryCoverageError):
    """Preserve verified membership even if price evidence is insufficient."""

    def __init__(self, reason: str, days: tuple[_Day, ...], prices: _Prices | None) -> None:
        super().__init__(reason)
        self.days = days
        self.prices = prices

    def evidence(self) -> dict[str, object]:
        return {
            "scope": "validation_listing_members_only", "daily": [_membership(day) for day in self.days],
            "initial_gaps": dict(Counter(self.prices.initial_gaps)) if self.prices else None,
            "unresolved": dict(Counter(self.prices.unresolved)) if self.prices else None,
            "prefix_dates": self.prices.prefix_dates if self.prices else None,
        }


def ListingImpact(
    connection: SQLiteConnection, history: TrainingHistorySourcePort, model: D25ProbabilityModel,
    check: Callable[[], None],
) -> dict[str, object]:
    """Audit listing age alone. A full prior-history eligibility claim requires the separate coverage bounds."""
    days = _validation_days(connection, history, model, check)
    profile = D25ProfileForFeatures(model.profile, model.features)
    prices = None
    daily = []
    try:
        prices = _read_closes(history, days, check)
        if prices.unresolved:
            raise HistoryCoverageError("listing_momentum_anchor_missing")
        for day in days:
            check()
            daily.append(_impact(day, prices.closes, profile))
    except HistoryCoverageError as exc:
        raise ListingEvidenceError(str(exc), days, prices) from exc
    except HistoryTrainingInputError as exc:
        raise ListingEvidenceError("listing_history_unavailable", days, prices) from exc
    return {
        "scope": "validation_listing_only", "required_prior": profile.history_sessions,
        "short_listing_rows": sum(row.short for day in days for row in day.samples),
        "anchor_dates": len({anchor for day in days for anchor in day.anchors}),
        "initial_gaps": dict(Counter(prices.initial_gaps)), "prefix_dates": prices.prefix_dates,
        "reproduced_days": sum(bool(day.anchors) for day in days), "daily": daily,
    }
