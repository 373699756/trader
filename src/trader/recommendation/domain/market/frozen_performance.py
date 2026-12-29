"""Observed closes for a frozen seat, separate from immutable settlement evidence."""

from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import date, datetime, time
from zoneinfo import ZoneInfo

from trader.recommendation.domain.market.models import MarketQuote
from trader.recommendation.domain.market.price_basis import (
    HistoryPriceAnchor,
    HistoryPriceBasis,
    ResolveHistoryPriceScale,
)

_SHANGHAI = ZoneInfo("Asia/Shanghai")


@dataclass(frozen=True, slots=True)
class FrozenClose:
    trade_date: date
    price: float | None
    gain_pct: float | None


@dataclass(frozen=True, slots=True)
class FrozenPerformance:
    closes: tuple[FrozenClose, ...]
    high_pct: float | None
    drawdown_pct: float | None
    status: str
    quote_close: FrozenClose | None = None
    retained_through: date | None = None


def FrozenClosePerformance(
    dates: tuple[date, ...], prices: tuple[HistoryPriceAnchor, ...], anchor: float | None,
    *, quote: MarketQuote | None, observed_at: datetime, snapshot_hash: str,
) -> FrozenPerformance:
    """Keep missing sessions in position. Only compare paired prices on a verified anchor."""
    by_day = {point.trade_date: point for point in prices}
    start = by_day.get(dates[0]) if dates else None
    if start is None or start.raw_close != anchor:
        unverified = tuple(
            FrozenClose(day, by_day[day].raw_close if day in by_day else None, None) for day in dates
        )
        return FrozenPerformance(unverified, None, None, "anchor_mismatch" if start else "missing")
    peak = start.qfq_close
    drawdown = 0.0
    closes = []
    for day in dates:
        point = by_day.get(day)
        if point is None:
            closes.append(FrozenClose(day, None, None))
            continue
        peak = max(peak, point.qfq_close)
        drawdown = min(drawdown, (point.qfq_close / peak - 1) * 100)
        closes.append(FrozenClose(day, point.raw_close, (point.qfq_close / start.qfq_close - 1) * 100))
    observed = [point for point in closes if point.price is not None]
    complete = len(observed) == len(closes)
    reference = None
    if quote is not None and len(dates) >= 2 and dates[-1] not in by_day:
        previous = by_day.get(dates[-2])
        if previous is not None:
            reference = _closing_reference(quote, observed_at, dates[-1], start, previous, snapshot_hash)
    return FrozenPerformance(
        tuple(closes), (peak / start.qfq_close - 1) * 100 if len(observed) > 1 else None,
        drawdown if len(observed) > 1 else None, "complete" if complete else "incomplete", reference,
    )


def _closing_reference(
    quote: MarketQuote, observed_at: datetime, day: date, start: HistoryPriceAnchor,
    previous: HistoryPriceAnchor, snapshot_hash: str,
) -> FrozenClose | None:
    """Check the exact preceding session before comparing a closing quote to the frozen basis."""
    if (quote.price is None or not math.isfinite(quote.price) or quote.price <= 0
            or quote.source_time.utcoffset() is None or quote.source_time < datetime.combine(day, time(15), _SHANGHAI)):
        return None
    scale = ResolveHistoryPriceScale(
        quote, HistoryPriceBasis(day, previous.trade_date, (previous,), snapshot_hash),
        observed_at=observed_at, historical_closes={previous.trade_date: previous.qfq_close},
    )
    if scale is None:
        return None
    gain_pct = (quote.price / scale / start.qfq_close - 1) * 100
    return FrozenClose(day, quote.price, gain_pct) if math.isfinite(gain_pct) else None


__all__ = [
    "FrozenClose",
    "FrozenClosePerformance",
    "FrozenPerformance",
]
