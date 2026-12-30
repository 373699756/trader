"""Adapt verified training facts to the shared market-calendar alignment contract."""

from __future__ import annotations

from collections.abc import Callable, Generator, Iterable, Sequence
from dataclasses import dataclass, replace
from datetime import date
from itertools import groupby
from typing import TypeVar

from trader.download.domain.history_revision import HistoryTrainingPoint, HistoryTrainingRow
from trader.recommendation.domain.market.history_alignment import (
    AlignedMarketSession,
    AlignMarketSession,
    MarketDailyObservation,
    SessionKind,
    ValidTradingValues,
)
from trader.training.domain.training_dates import MAX_TRAINING_SESSIONS

_Projected = TypeVar("_Projected")


def AlignmentReadDates(calendar: Sequence[date], requested: frozenset[date]) -> frozenset[date]:
    """Include bounded earlier facts to seed a leading no-trade interval causally."""
    if not requested:
        return frozenset()
    cutoff = max(requested)
    return frozenset(day for day in calendar[-MAX_TRAINING_SESSIONS:] if day <= cutoff)


def AlignTrainingRows(
    rows: Iterable[HistoryTrainingRow],
    calendar: Sequence[date],
    listing_intervals: tuple[tuple[str, date, date | None], ...] = (),
    *,
    start: date | None = None,
    on_prefix_day: Callable[[date, int], None] | None = None,
) -> Generator[HistoryTrainingRow, None, None]:
    yield from _align(
        rows, calendar, listing_intervals, False, lambda _source, aligned: aligned,
        start=start, on_prefix_day=on_prefix_day,
    )


@dataclass(frozen=True, slots=True)
class AlignedTrainingFact:
    source: HistoryTrainingRow | None
    aligned: HistoryTrainingRow


def AlignTrainingFacts(
    rows: Iterable[HistoryTrainingRow],
    calendar: Sequence[date],
    listing_intervals: tuple[tuple[str, date, date | None], ...],
    *,
    start: date | None = None,
    on_prefix_day: Callable[[date, int], None] | None = None,
) -> Generator[AlignedTrainingFact, None, None]:
    """Seed the leading session state before projecting source evidence and OHLCV inputs."""
    yield from _align(
        rows, calendar, listing_intervals, True, AlignedTrainingFact,
        start=start, on_prefix_day=on_prefix_day,
    )


def _align(
    rows: Iterable[HistoryTrainingRow],
    calendar: Sequence[date],
    listing_intervals: tuple[tuple[str, date, date | None], ...],
    require_ohlcv: bool,
    project: Callable[[HistoryTrainingRow | None, HistoryTrainingRow], _Projected],
    *,
    start: date | None = None,
    on_prefix_day: Callable[[date, int], None] | None = None,
) -> Generator[_Projected, None, None]:
    """Keep absent sessions in each known stock's timeline without future filling.

    A wholly absent source day is a source gap, not evidence of a market-wide
    suspension. Explicit unavailable cells remain distinguishable from absent rows.
    """
    groups = iter(groupby(rows, key=lambda row: row.trade_date))
    current = next(groups, None)
    previous: dict[str, AlignedMarketSession | HistoryTrainingRow] = {}
    facts: dict[str, HistoryTrainingRow] = {}
    lifetimes = {code: (start, end) for code, start, end in listing_intervals}
    for day in calendar:
        if current is None:
            break
        if current[0] < day:
            raise ValueError("history_alignment_calendar_mismatch")
        if current[0] != day:
            if facts:
                raise ValueError("history_alignment_source_day_missing")
            continue
        observed: dict[str, HistoryTrainingRow] = {}
        for observed_row in current[1]:
            if observed_row.code in observed:
                raise ValueError("history_alignment_duplicate_row")
            observed[observed_row.code] = observed_row
        prefix = start is not None and day < start
        codes = facts.keys() | observed.keys()
        for code in codes if prefix else sorted(codes):
            lifetime = lifetimes.get(code)
            if lifetime is not None and (day < lifetime[0] or (lifetime[1] is not None and day >= lifetime[1])):
                previous.pop(code, None)
                facts.pop(code, None)
                continue
            source = observed.get(code)
            row = source if source is not None else replace(facts[code], trade_date=day, point=None, cell_status="unknown_missing")
            prior = previous.get(code)
            if prior is not None and prior.trade_date >= day:
                raise ValueError("history_alignment_order_invalid")
            if row.cell_status in {None, "complete"}:
                # A trading row supersedes the prior valuation, even when invalid.
                # Materialize prefix state only if a later gap or suspension needs it.
                facts[code] = row
                previous[code] = row
                if prefix:
                    continue
                point = row.point
                if point is not None and ValidTradingValues(
                    point.qfq_close_price, point.qfq_amount, point.qfq_open, point.qfq_high, point.qfq_low, point.raw_volume,
                ) and (not require_ohlcv or None not in (point.qfq_open, point.qfq_high, point.qfq_low, point.raw_volume)):
                    yield project(source, row)
                else:
                    previous.pop(code)
                    yield project(source, replace(row, point=None))
                continue
            if isinstance(prior, HistoryTrainingRow):
                prior = _align_session(prior, None, require_ohlcv)
            aligned = _align_session(row, prior, require_ohlcv)
            if aligned is not None:
                previous[code] = aligned
            else:
                previous.pop(code, None)
            facts[code] = row
            if prefix:
                continue
            point = _training_point(day, row.point, aligned) if aligned is not None else None
            yield project(source, replace(
                row,
                point=point,
                cell_status="unknown_missing"
                if aligned is not None and aligned.kind == "estimated"
                else row.cell_status,
            ))
        if prefix and on_prefix_day is not None:
            on_prefix_day(day, len(observed))
        current = next(groups, None)
    if current is not None:
        raise ValueError("history_alignment_row_outside_calendar")


def _align_session(
    row: HistoryTrainingRow, previous: AlignedMarketSession | None, require_ohlcv: bool,
) -> AlignedMarketSession | None:
    aligned = AlignMarketSession(row.trade_date, _observation(row), previous)
    if require_ohlcv and aligned is not None and None in (
        aligned.open_price, aligned.high, aligned.low, aligned.volume,
    ):
        return None
    return aligned


def _training_point(
    day: date, observed: HistoryTrainingPoint | None, aligned: AlignedMarketSession,
) -> HistoryTrainingPoint:
    if observed is not None and (
        aligned.kind == "suspended"
        and observed.qfq_close_price is not None
        and observed.qfq_close_price > 0
    ):
        return replace(
            observed,
            qfq_close_price=aligned.close,
            qfq_amount=aligned.amount,
            qfq_open=aligned.open_price,
            qfq_high=aligned.high,
            qfq_low=aligned.low,
            raw_volume=aligned.volume,
        )
    # A carry-forward valuation preserves the date without acquiring source price evidence.
    return HistoryTrainingPoint(
        day, aligned.close, aligned.amount, aligned.open_price, aligned.high, aligned.low, aligned.volume,
    )


def _observation(row: HistoryTrainingRow) -> MarketDailyObservation:
    kind: SessionKind = (
        "suspended"
        if row.cell_status == "supplier_marked_suspended"
        else "estimated"
        if row.cell_status in {"tencent_inferred_suspended", "unknown_missing"}
        else "trading"
        if row.cell_status in {None, "complete"}
        else "invalid"
    )
    point = row.point
    return MarketDailyObservation(
        row.trade_date,
        point.qfq_close_price if point else None,
        point.qfq_amount if point else None,
        point.qfq_open if point else None,
        point.qfq_high if point else None,
        point.qfq_low if point else None,
        point.raw_volume if point else None,
        kind,
    )


__all__ = ["AlignTrainingRows", "AlignTrainingFacts", "AlignedTrainingFact", "AlignmentReadDates"]
