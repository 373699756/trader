"""Read V8's intraday inputs from the published raw bars and adopted company cache."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime
from math import isfinite
from pathlib import Path

from trader.download.infra.market_history_inputs import MarketPrice, ReadMarketHistory
from trader.infra.sqlite_policy import SQLiteIoPolicy
from trader.recommendation.domain.market.research import FinancialReportIsFresh, ProjectCompanyFinancialReport
from trader.recommendation.domain.v8 import V8_WINDOW, V8LocalFinancial, V8Price
from trader.recommendation.infra.market_data.published_company_research import PublishedCompanyResearch


@dataclass(frozen=True, slots=True)
class V8LocalHistory:
    dates: tuple[date, ...]
    codes: frozenset[str]
    observed_at: datetime
    source_hash: str
    rows: tuple[V8Price, ...]


def _price(row: MarketPrice) -> V8Price | None:
    shares = row.volume_shares
    if shares is None or not isfinite(shares) or shares <= 0 or row.turnover_rate <= 0:
        return None
    vwap = row.amount / shares
    if (
        not row.low - 0.01 <= vwap <= row.high + 0.01
        or not row.low <= row.close <= row.high
        or not row.low <= row.open <= row.high
    ):
        return None
    return V8Price(
        row.trade_date, row.code, row.open, row.high, row.low, row.close,
        shares / 100, row.amount / 1000, vwap, row.turnover_rate,
    )


def ReadV8LocalHistory(
    root: Path, *, trade_dates: tuple[date, ...], codes: frozenset[str], as_of: datetime,
    sqlite_policy: SQLiteIoPolicy, cached: V8LocalHistory | None,
) -> V8LocalHistory:
    """Read newly eligible symbols once. Never combine two different publications."""
    if len(trade_dates) != V8_WINDOW - 1 or trade_dates[-1] >= as_of.date():
        raise ValueError("v8_model_window_invalid")
    if cached is not None and cached.dates != trade_dates:
        cached = None
    if cached is not None and cached.observed_at > as_of:
        raise ValueError("v8_panel_not_visible")
    if cached is not None and cached.codes.issuperset(codes):
        return cached
    missing = codes - cached.codes if cached else codes
    history = ReadMarketHistory(root, trade_dates=trade_dates, codes=missing, sqlite_policy=sqlite_policy)
    if cached is not None and history.source_hash != cached.source_hash:
        cached = None
        history = ReadMarketHistory(root, trade_dates=trade_dates, codes=codes, sqlite_policy=sqlite_policy)
    if history.observed_at > as_of:
        raise ValueError("v8_panel_not_visible")
    rows = tuple(bar for row in history.rows if (bar := _price(row)) is not None)
    if cached is not None:
        rows = cached.rows + rows
        codes = cached.codes | codes
    return V8LocalHistory(trade_dates, codes, history.observed_at, history.source_hash, rows)


def ReadV8Financials(
    research: PublishedCompanyResearch, maximum_age_days: int, codes: frozenset[str], as_of: datetime,
) -> tuple[V8LocalFinancial, ...]:
    observations = research.cached(sorted(codes), include_structured=True, as_of=as_of)
    results: list[V8LocalFinancial] = []
    for code, item in observations.items():
        source = item.financial_scoring_observation
        adopted = item.financial_scoring_adopted_at
        if source is None or adopted is None or adopted > as_of or source.observation.financial.code != code:
            continue
        report = ProjectCompanyFinancialReport(source.observation.financial, as_of)
        if report is None or not FinancialReportIsFresh(report, as_of, maximum_age_days=maximum_age_days):
            continue
        eps, book, growth = report.basic_eps, report.book_value_per_share, report.revenue_growth_pct
        if eps is None or book is None or growth is None:
            continue
        if eps > 0 and book > 0 and all(isfinite(value) for value in (eps, book, growth)):
            results.append(V8LocalFinancial(code, source.available_at, eps, book, growth))
    return tuple(results)
