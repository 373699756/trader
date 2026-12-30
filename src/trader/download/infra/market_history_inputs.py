"""Read original daily prices from one verified history publication."""

from __future__ import annotations

import math
from contextlib import closing
from dataclasses import dataclass
from datetime import date, datetime, time
from pathlib import Path

from trader.download.domain.published_history import PublishedHistoryCell, ValidatePublishedHistoryCodes
from trader.download.infra.history_snapshot_inspection import LoadPublishedHistorySnapshot
from trader.download.infra.history_snapshot_reader import HistorySnapshotReader
from trader.infra.clock.shanghai import InShanghaiTime
from trader.infra.sqlite_policy import SQLiteIoPolicy


@dataclass(frozen=True, slots=True)
class MarketPrice:
    """Unadjusted yuan prices, amount in yuan and ordinary turnover in percentage points."""

    trade_date: date
    code: str
    open: float
    high: float
    low: float
    close: float
    amount: float
    turnover_rate: float
    volume_shares: float | None


@dataclass(frozen=True, slots=True)
class MarketHistory:
    # The history source supplies a readiness floor for the cutoff day. Consumers
    # must also observe the actual read and supplement receipt times before use.
    observed_at: datetime
    source_hash: str
    rows: tuple[MarketPrice, ...]


def _price(cell: PublishedHistoryCell) -> MarketPrice | None:
    raw = cell.unadjusted
    if (
        raw is None
        or raw.trading_status != "trading"
        or raw.open_price is None
        or raw.high_price is None
        or raw.low_price is None
        or raw.close_price is None
        or raw.amount is None
        or raw.turnover is None
    ):
        return None
    prices = (raw.open_price, raw.high_price, raw.low_price, raw.close_price)
    if (
        not all(math.isfinite(value) for value in (*prices, raw.amount, raw.turnover))
        or min(prices) <= 0
        or raw.amount < 0
        or raw.turnover < 0
    ):
        raise ValueError("v8_history_values_invalid")
    if raw.amount == 0:
        return None
    return MarketPrice(cell.trade_date, cell.code, *prices, raw.amount, raw.turnover, raw.volume)


def ReadMarketHistory(
    root: Path, *, trade_dates: tuple[date, ...], codes: frozenset[str], sqlite_policy: SQLiteIoPolicy,
) -> MarketHistory:
    """Stream the exact requested sessions without filling absent stocks or dates."""
    ValidatePublishedHistoryCodes(codes)
    if not trade_dates or any(type(day) is not date for day in trade_dates):
        raise ValueError("v8_history_calendar_invalid")
    history = LoadPublishedHistorySnapshot(root, sqlite_policy=sqlite_policy)
    start, end = trade_dates[0], trade_dates[-1]
    if trade_dates != tuple(day for day in history.calendar.open_dates if start <= day <= end):
        raise ValueError("v8_history_calendar_mismatch")
    observed = InShanghaiTime(history.source.observed_at)
    if observed < datetime.combine(history.snapshot.data_cutoff, time(15), tzinfo=observed.tzinfo):
        raise ValueError("v8_history_visibility_invalid")
    reader = HistorySnapshotReader(root, sqlite_policy=sqlite_policy)
    allowed = frozenset(trade_dates)
    previous: tuple[str, date] | None = None
    rows: list[MarketPrice] = []
    with closing(reader.iter_published_range_by_code(start, end, history.snapshot, codes=codes)) as cells:
        for cell in cells:
            key = (cell.code, cell.trade_date)
            if cell.code not in codes or cell.trade_date not in allowed or (previous is not None and key <= previous):
                raise ValueError("v8_history_row_invalid")
            previous = key
            price = _price(cell)
            if price is not None:
                rows.append(price)
    return MarketHistory(observed, history.snapshot.content_hash, tuple(rows))


__all__ = ["MarketHistory", "MarketPrice", "ReadMarketHistory"]
