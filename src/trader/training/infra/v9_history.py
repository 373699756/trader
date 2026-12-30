"""Build V9 windows from one verified publication without filling missing prices."""

from __future__ import annotations

from collections.abc import Callable, Generator
from contextlib import closing
from dataclasses import dataclass, replace
from datetime import date, datetime, time
from itertools import groupby
from math import isfinite
from pathlib import Path

import numpy as np
from numpy.typing import NDArray

from trader.download.domain.published_history import PublishedHistoryCell, ValidatePublishedHistoryCodes
from trader.download.infra.history_snapshot_inspection import (
    HistorySnapshotInspectionError,
    LoadPublishedHistorySnapshot,
    PublishedHistorySnapshot,
)
from trader.download.infra.history_snapshot_reader import HistorySnapshotReadError, HistorySnapshotReader
from trader.infra.clock.shanghai import InShanghaiTime
from trader.infra.sqlite_policy import SQLiteIoPolicy
from trader.recommendation.domain.market.models import MarketQuote
from trader.recommendation.domain.market.quote_freshness import DEFAULT_QUOTE_SESSION_TIMES, IsProvisionalClose
from trader.recommendation.domain.publication.models import Strategy
from trader.training.domain.v9 import BuildV9Features, V9_FEATURES, V9_LOOKBACK, V9Horizon, V9Outcomes

_MAX_CODES = 6_000
_GAP = 5
_EVALUATION = 20
_CENT = 0.0100000001
_Bar = tuple[float, float, float, float, float, float, float]


@dataclass(frozen=True, slots=True)
class V9History:
    dates: tuple[date, ...]
    codes: frozenset[str]
    observed_at: datetime
    source_hash: str
    as_of: datetime
    rows: tuple[tuple[str, tuple[_Bar, ...]], ...]


@dataclass(frozen=True, slots=True)
class V9Samples:
    features: NDArray[np.float32]
    excess: NDArray[np.float64]
    severe: NDArray[np.bool_]
    groups: tuple[int, ...]
    dates: tuple[date, ...]
    source_cutoff: date
    source_hash: str


def _publication(root: Path, sqlite_policy: SQLiteIoPolicy, as_of: datetime) -> PublishedHistorySnapshot:
    try:
        history = LoadPublishedHistorySnapshot(root, sqlite_policy=sqlite_policy)
    except HistorySnapshotInspectionError as exc:
        raise ValueError("v9_history_unavailable") from exc
    observed = InShanghaiTime(history.source.observed_at)
    cutoff = history.snapshot.data_cutoff
    if (
        not datetime.combine(cutoff, time(15), tzinfo=observed.tzinfo) <= observed <= as_of
        or history.calendar.open_dates[-1] != cutoff
    ):
        raise ValueError("v9_history_not_visible")
    return history


def _series(
    history: PublishedHistorySnapshot,
    dates: tuple[date, ...],
    codes: frozenset[str],
    sqlite_policy: SQLiteIoPolicy,
    check: Callable[[], None] | None = None,
) -> Generator[tuple[str, tuple[PublishedHistoryCell, ...]], None, None]:
    reader = HistorySnapshotReader(history.root, sqlite_policy=sqlite_policy)
    allowed = frozenset(dates)
    try:
        with closing(reader.iter_published_range_by_code(
            dates[0], dates[-1], history.snapshot, codes=codes, check=check,
        )) as rows:
            previous = ""
            for code, group in groupby(rows, key=lambda cell: cell.code):
                cells = tuple(group)
                days = tuple(cell.trade_date for cell in cells)
                if code not in codes or code <= previous or not allowed.issuperset(days) or days != tuple(sorted(set(days))):
                    raise ValueError("v9_history_row_invalid")
                previous = code
                yield code, cells
    except HistorySnapshotReadError as exc:
        raise ValueError("v9_history_unavailable") from exc


def _bar(
    opening: float | None,
    high: float | None,
    low: float | None,
    close: float | None,
    shares: float | None,
    amount: float | None,
    turnover: float | None,
    expansion: float = 1,
) -> _Bar | None:
    if (
        opening is None or high is None or low is None or close is None
        or shares is None or amount is None or turnover is None
        or not all(isfinite(x) and x > 0 for x in (opening, high, low, close, shares, amount, turnover))
        or not low <= opening <= high or not low <= close <= high
        or not low - _CENT <= amount / shares <= high + _CENT
    ):
        return None
    return opening, high, low, close, shares * expansion, amount * expansion, turnover * expansion


def _published_bar(cell: PublishedHistoryCell) -> _Bar | None:
    raw = cell.unadjusted
    if raw is None or raw.trading_status != "trading":
        return None
    return _bar(raw.open_price, raw.high_price, raw.low_price, raw.close_price, raw.volume, raw.amount, raw.turnover)


def ReadV9History(
    root: Path,
    *,
    trade_dates: tuple[date, ...],
    codes: frozenset[str],
    as_of: datetime,
    sqlite_policy: SQLiteIoPolicy,
    cached: V9History | None = None,
) -> V9History:
    """Read only the preceding sessions. A new publication invalidates the entire cached panel."""
    as_of = InShanghaiTime(as_of)
    ValidatePublishedHistoryCodes(codes)
    if len(trade_dates) != V9_LOOKBACK or trade_dates[-1] >= as_of.date() or len(codes) > _MAX_CODES:
        raise ValueError("v9_history_window_invalid")
    history = _publication(root, sqlite_policy, as_of)
    if tuple(day for day in history.calendar.open_dates if day < as_of.date())[-V9_LOOKBACK:] != trade_dates:
        raise ValueError("v9_history_calendar_mismatch")
    identity = history.snapshot.content_hash
    if cached is not None and cached.dates == trade_dates and cached.source_hash == identity:
        if cached.codes.issuperset(codes):
            return replace(cached, as_of=as_of)
        rows = list(cached.rows)
        missing = codes - cached.codes
        codes = codes | cached.codes
    else:
        rows = []
        missing = codes
    if len(codes) > _MAX_CODES:
        raise ValueError("v9_universe_limit")
    with closing(_series(history, trade_dates, missing, sqlite_policy)) as series:
        for code, cells in series:
            bars = tuple(bar for cell in cells if (bar := _published_bar(cell)) is not None)
            if len(bars) == V9_LOOKBACK:
                rows.append((code, bars))
    return V9History(trade_dates, codes, InShanghaiTime(history.source.observed_at), identity, as_of, tuple(rows))


def _signal(quote: MarketQuote, previous: float, as_of: datetime) -> _Bar | None:
    source = InShanghaiTime(quote.source_time)
    sessions = DEFAULT_QUOTE_SESSION_TIMES
    minute = source.hour * 60 + source.minute
    if (
        source.date() != as_of.date() or not source <= InShanghaiTime(quote.received_time) <= as_of
        or quote.is_st or quote.is_suspended or quote.is_blacklisted or quote.has_major_regulatory_risk
        or quote.previous_close is None or not isfinite(quote.previous_close)
        or abs(quote.previous_close - previous) > _CENT
        or minute < sessions.morning_open or (source.hour >= 15) != (as_of.hour >= 15)
        or IsProvisionalClose(quote, as_of)
    ):
        return None
    morning = sessions.morning_close - sessions.morning_open
    elapsed = min(morning, minute - sessions.morning_open) + max(0, minute - sessions.afternoon_open)
    expansion = 1.0 if source.hour >= 15 else (morning + sessions.afternoon_close - sessions.afternoon_open) / max(15, elapsed)
    return _bar(
        quote.open_price, quote.high, quote.low, quote.price, quote.volume, quote.amount, quote.turnover_rate, expansion,
    )


def V9OnlineFeatures(
    history: V9History, quotes: tuple[MarketQuote, ...],
) -> tuple[tuple[str, ...], NDArray[np.float32]]:
    """Quotes must already have passed the caller's source freshness and strategy gates."""
    if len(quotes) > _MAX_CODES or len({item.code for item in quotes}) != len(quotes):
        raise ValueError("v9_quote_population_invalid")
    if history.observed_at > history.as_of or history.dates[-1] >= history.as_of.date():
        raise ValueError("v9_history_not_visible")
    prior = dict(history.rows)
    windows = []
    codes = []
    for quote in quotes:
        bars = prior.get(quote.code)
        if bars is None:
            continue
        signal = _signal(quote, bars[-1][3], history.as_of)
        if signal is not None:
            codes.append(quote.code)
            windows.append((*bars, signal))
    if not windows:
        return (), np.empty((0, len(V9_FEATURES)), dtype=np.float32)
    features = BuildV9Features(np.asarray(windows, dtype=np.float64))
    usable = features[:, V9_FEATURES.index("atr20_fraction")] > 0
    return tuple(code for code, valid in zip(codes, usable, strict=True) if valid), features[usable].astype(np.float32)


def _aligned_anchor(
    previous: NDArray[np.float64],
    reference: NDArray[np.float64],
    current: NDArray[np.float64],
    adjusted_previous: NDArray[np.float64],
    adjusted_current: NDArray[np.float64],
) -> NDArray[np.bool_]:
    """Check the raw anchor explicitly. A missing provider preclose needs independent price evidence."""
    reported = np.isfinite(reference) & (reference > 0) & (np.abs(previous - reference) <= _CENT)
    # Some published daily bars omit the reference price. For those only, verify the observed
    # preceding close against the same two dates in the adjusted series, without filling a missing bar.
    comparable = current * adjusted_previous / adjusted_current
    corroborated = np.isnan(reference) & np.isfinite(comparable) & (np.abs(previous - comparable) <= _CENT)
    return reported | corroborated


def _append(
    cells: tuple[PublishedHistoryCell, ...],
    strategy: Strategy,
    offsets: dict[date, int],
    selected: NDArray[np.intp],
    counts: NDArray[np.intp],
    features: NDArray[np.float32],
    returns: NDArray[np.float64],
    severe: NDArray[np.bool_],
) -> None:
    horizon = V9Horizon(strategy)
    raw = np.full((len(offsets), 7), np.nan)
    close = np.full(len(offsets), np.nan)
    low = np.full(len(offsets), np.nan)
    preclose = np.full(len(offsets), np.nan)
    for cell in cells:
        index = offsets[cell.trade_date]
        bar = _published_bar(cell)
        if bar is not None:
            raw[index] = bar
        if cell.unadjusted is not None and cell.unadjusted.preclose is not None:
            preclose[index] = cell.unadjusted.preclose
        adjusted = cell.qfq
        if (
            cell.status == "complete" and adjusted is not None and adjusted.trading_status == "trading"
            and adjusted.low_price is not None and adjusted.close_price is not None
            and adjusted.close_price >= adjusted.low_price > 0
            and (adjusted.reconstructed_from is None or adjusted.reconstructed_from <= cell.trade_date)
        ):
            close[index] = adjusted.close_price
            low[index] = adjusted.low_price
    view = np.lib.stride_tricks.sliding_window_view
    valid = np.asarray(view(np.isfinite(raw[:, 0]), V9_LOOKBACK + 1).all(axis=1))[:-horizon]
    valid &= view(np.isfinite(close[V9_LOOKBACK:]), horizon + 1).all(axis=1)
    prior = slice(V9_LOOKBACK - 1, -horizon - 1)
    signal = slice(V9_LOOKBACK, -horizon)
    valid &= _aligned_anchor(raw[prior, 3], preclose[signal], raw[signal, 3], close[prior], close[signal])
    days = np.flatnonzero(valid[selected])
    if not len(days):
        return
    starts = selected[days]
    windows = view(raw, V9_LOOKBACK + 1, axis=0).swapaxes(1, 2)[starts]
    columns = BuildV9Features(windows)
    atr = columns[:, V9_FEATURES.index("atr20_fraction")]
    usable = atr > 0
    if not usable.any():
        return
    days = days[usable]
    signals = starts[usable] + V9_LOOKBACK
    result, losses = V9Outcomes(
        strategy, view(close, horizon + 1)[signals], view(low, horizon)[signals + 1], atr[usable],
    )
    slots = counts[days]
    features[days, slots] = columns[usable]
    returns[days, slots] = result
    severe[days, slots] = losses
    counts[days] += 1


def ReadV9Samples(
    root: Path,
    strategy: Strategy,
    fit_dates: int,
    as_of: datetime,
    sqlite_policy: SQLiteIoPolicy,
    check: Callable[[], None],
) -> V9Samples:
    history = _publication(root, sqlite_policy, as_of)
    horizon = V9Horizon(strategy)
    if type(fit_dates) is not int or fit_dates not in (250, 500):
        raise ValueError("v9_invalid_fit_dates")
    sessions = V9_LOOKBACK + fit_dates + 2 * (_GAP + _EVALUATION) + horizon
    dates = history.calendar.open_dates[-sessions:]
    if len(dates) != sessions:
        raise ValueError("v9_history_insufficient")
    selected = np.r_[:fit_dates, fit_dates + _GAP:fit_dates + _GAP + _EVALUATION,
                     fit_dates + 2 * _GAP + _EVALUATION:fit_dates + 2 * (_GAP + _EVALUATION)]
    signals = tuple(dates[V9_LOOKBACK + index] for index in selected)
    offsets = {day: index for index, day in enumerate(dates)}
    universe = {item.code: item for item in history.universe.securities}
    if not 2 <= len(universe) <= _MAX_CODES:
        raise ValueError("v9_universe_limit")
    counts = np.zeros(len(signals), dtype=np.intp)
    shape = len(signals), len(universe)
    features = np.empty((*shape, len(V9_FEATURES)), dtype=np.float32)
    returns = np.empty(shape, dtype=np.float64)
    severe = np.empty(shape, dtype=np.bool_)
    with closing(_series(history, dates, frozenset(universe), sqlite_policy, check)) as series:
        for code, rows in series:
            check()
            member = universe[code]
            cells = tuple(
                row for row in rows if row.trade_date >= member.listed_on
                and (member.delisted_on is None or row.trade_date < member.delisted_on)
            )
            _append(cells, strategy, offsets, selected, counts, features, returns, severe)
    if np.any(counts < 2):
        raise ValueError("v9_daily_population_insufficient")
    # Compact in place, preserving day groups and stable code order without a second full matrix.
    groups = tuple(int(count) for count in counts)
    size = sum(groups)
    x = features.reshape(-1, len(V9_FEATURES))[:size]
    y = returns.ravel()[:size]
    losses = severe.ravel()[:size]
    start = 0
    for day, count in enumerate(groups):
        check()
        target = slice(start, start + count)
        values = returns[day, :count]
        y[target] = values - values.mean()
        x[target] = features[day, :count]
        losses[target] = severe[day, :count]
        start += count
    return V9Samples(x, y, losses, groups, signals, dates[-1], history.snapshot.content_hash)


__all__ = [
    "V9History",
    "V9Samples",
    "ReadV9History",
    "ReadV9Samples",
    "V9OnlineFeatures",
]
