"""Assemble local price, report and live quote inputs for an intraday research score."""

from __future__ import annotations

from datetime import datetime, time
from math import isfinite

from trader.recommendation.domain.market.models import MarketQuote
from trader.recommendation.domain.market.quote_freshness import (
    QuoteFreshnessAgeSeconds,
    QuoteSessionTimes,
    QuoteSnapshotTime,
)
from trader.recommendation.domain.v8 import V8_UNIVERSE_SIZE, V8_WINDOW, V8LocalFinancial, V8LocalSignal, V8Price
from trader.recommendation.domain.v8_factors import V8_STEPS


def _estimate(
    series: list[V8Price], quote: MarketQuote, industry: str, financial: V8LocalFinancial,
    observed: datetime, sessions: QuoteSessionTimes,
) -> V8LocalSignal | None:
    price, previous = quote.price, quote.previous_close
    opening, high, low = quote.open_price, quote.high, quote.low
    shares, amount, turnover = quote.volume, quote.amount, quote.turnover_rate
    if (
        price is None or previous is None or opening is None or high is None or low is None
        or shares is None or amount is None or turnover is None or quote.is_suspended or quote.is_st
        or quote.is_blacklisted or quote.has_major_regulatory_risk
        or not all(isfinite(x) and x > 0 for x in (price, previous, opening, high, low, shares, amount, turnover))
        or not low <= price <= high or not low <= opening <= high
        or not low - 0.01 <= amount / shares <= high + 0.01
    ):
        return None
    first_step = series[1 - V8_STEPS].trade_date
    if financial.available_at > datetime.combine(first_step, time(15), tzinfo=observed.tzinfo):
        return None
    if abs(previous - series[-1].close) > 0.01 or not industry.strip():
        return None
    source = quote.source_time.astimezone(observed.tzinfo)
    minute = source.hour * 60 + source.minute
    if minute < sessions.morning_open or minute >= 15 * 60:
        return None
    morning = sessions.morning_close - sessions.morning_open
    elapsed = min(morning, minute - sessions.morning_open) + max(
        0, min(minute, sessions.afternoon_close) - sessions.afternoon_open,
    )
    # Bound extrapolation at the open and exclude the lunch break.
    expansion = (morning + sessions.afternoon_close - sessions.afternoon_open) / max(15, elapsed)
    lots = shares / 100 * expansion
    thousands = amount / 1000 * expansion
    return V8LocalSignal(
        trade_date=observed.date(), ts_code=quote.code, open=opening, high=high, low=low, close=price,
        pct_chg=(price / previous - 1) * 100, vol=lots, amount=thousands, vwap=amount / shares,
        turnover_rate=turnover * expansion, financial=financial, industry=industry,
        float_market_cap=price * shares / (turnover / 100) / 10_000,
    )


def EstimateV8Intraday(
    history: tuple[V8Price, ...], quotes: tuple[MarketQuote, ...], industries: tuple[tuple[str, str], ...],
    *, financials: tuple[V8LocalFinancial, ...], observed: datetime, sessions: QuoteSessionTimes, max_age: float,
) -> tuple[V8Price, ...]:
    """Join the same 67 completed sessions to a fresh point-in-time market snapshot."""
    anchor = QuoteSnapshotTime(observed, sessions=sessions)
    if not sessions.morning_open <= observed.hour * 60 + observed.minute < 15 * 60:
        raise ValueError("v8_intraday_window_closed")
    sectors = dict(industries)
    reports = {item.code: item for item in financials if item.code in sectors}
    by_code: dict[str, list[V8Price]] = {}
    for row in history:
        if row.trade_date >= observed.date():
            raise ValueError("v8_future_bar")
        if row.ts_code in reports:
            by_code.setdefault(row.ts_code, []).append(row)
    result: list[V8Price] = []
    selected: set[str] = set()
    for quote in quotes:
        series = by_code.get(quote.code)
        if (
            not series or len(series) != V8_WINDOW - 1 or quote.received_time > observed
            or (anchor is not None and quote.source_time < anchor)
            or QuoteFreshnessAgeSeconds(quote.source_time, observed, sessions=sessions) > max_age
        ):
            continue
        series.sort(key=lambda bar: bar.trade_date)
        estimated = _estimate(series, quote, sectors[quote.code], reports[quote.code], observed, sessions)
        if estimated is None:
            continue
        if quote.code in selected:
            raise ValueError("v8_duplicate_quote")
        result.extend(series)
        result.append(estimated)
        selected.add(quote.code)
    if len(selected) < V8_UNIVERSE_SIZE:
        if len(reports) < V8_UNIVERSE_SIZE:
            raise ValueError("v8_financial_coverage_short")
        raise ValueError("v8_intraday_coverage_short")
    return tuple(result)


__all__ = ["EstimateV8Intraday"]
