"""Observed closes for a frozen seat, separate from immutable settlement evidence."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date

from trader.recommendation.domain.market.price_basis import HistoryPriceAnchor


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


def FrozenClosePerformance(
    dates: tuple[date, ...], prices: tuple[HistoryPriceAnchor, ...], anchor: float | None,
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
    return FrozenPerformance(
        tuple(closes), (peak / start.qfq_close - 1) * 100 if len(observed) > 1 else None,
        drawdown if len(observed) > 1 else None, "complete" if complete else "incomplete",
    )


__all__ = [
    "FrozenClose",
    "FrozenClosePerformance",
    "FrozenPerformance",
]
