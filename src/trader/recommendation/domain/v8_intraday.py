"""Estimate only the signal-day row from a visible quote and completed M-2-M inputs."""

from __future__ import annotations

from datetime import datetime
from math import isfinite

from trader.recommendation.domain.market.models import MarketQuote
from trader.recommendation.domain.market.quote_freshness import (
    QuoteFreshnessAgeSeconds,
    QuoteSessionTimes,
    QuoteSnapshotTime,
)
from trader.recommendation.domain.v8 import V8_UNIVERSE_SIZE, V8_WINDOW, V8Bar


def _estimate(
    series: list[V8Bar], quote: MarketQuote, industry: str, observed: datetime, sessions: QuoteSessionTimes,
) -> V8Bar | None:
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
    last = series[-1]
    if abs(previous - last.close) > 0.01 or last.turnover_rate <= 0:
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
    recent = series[-5:]
    traded = sum(bar.amount for bar in recent)
    prior_lots = sum(bar.vol for bar in recent)
    if traded <= 0 or prior_lots <= 0:
        return None
    ratio = quote.volume_ratio
    if ratio is None or not isfinite(ratio) or ratio <= 0:
        ratio = lots * len(recent) / prior_lots
    # Keep each observed five-session order-flow share. No live order-level feed is implied.
    flow_scale = thousands / traded
    repricing = price / previous
    projected_turnover = turnover * expansion
    return V8Bar(
        trade_date=observed.date(), ts_code=quote.code, open=opening, high=high, low=low, close=price,
        pre_close=previous, pct_chg=(repricing - 1) * 100, vol=lots, amount=thousands, vwap=amount / shares,
        turnover_rate=projected_turnover, turnover_rate_f=projected_turnover * last.turnover_rate_f / last.turnover_rate,
        volume_ratio=ratio, pe_ttm=last.pe_ttm * repricing, pb=last.pb * repricing, ps_ttm=last.ps_ttm * repricing,
        net_mf_amount=sum(bar.net_mf_amount for bar in recent) * flow_scale,
        buy_sm_amount=sum(bar.buy_sm_amount for bar in recent) * flow_scale,
        buy_lg_amount=sum(bar.buy_lg_amount for bar in recent) * flow_scale,
        buy_elg_amount=sum(bar.buy_elg_amount for bar in recent) * flow_scale,
        industry=industry, float_market_cap=last.float_market_cap * repricing,
    )


def EstimateV8Intraday(
    history: tuple[V8Bar, ...], quotes: tuple[MarketQuote, ...], industries: tuple[tuple[str, str], ...],
    *, observed: datetime, sessions: QuoteSessionTimes, max_age: float,
) -> tuple[V8Bar, ...]:
    """Join the same 67 completed sessions to a fresh point-in-time market snapshot."""
    anchor = QuoteSnapshotTime(observed, sessions=sessions)
    if not sessions.morning_open <= observed.hour * 60 + observed.minute < 15 * 60:
        raise ValueError("v8_intraday_window_closed")
    sectors = dict(industries)
    by_code: dict[str, list[V8Bar]] = {}
    for row in history:
        if row.trade_date >= observed.date():
            raise ValueError("v8_future_bar")
        if row.ts_code in sectors:
            by_code.setdefault(row.ts_code, []).append(row)
    result: list[V8Bar] = []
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
        estimated = _estimate(series, quote, sectors[quote.code], observed, sessions)
        if estimated is None:
            continue
        if quote.code in selected:
            raise ValueError("v8_duplicate_quote")
        result.extend(series)
        result.append(estimated)
        selected.add(quote.code)
    if len(selected) < V8_UNIVERSE_SIZE:
        raise ValueError("v8_intraday_coverage_short")
    return tuple(result)


__all__ = ["EstimateV8Intraday"]
