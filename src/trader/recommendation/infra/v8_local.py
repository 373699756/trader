"""Read V8's intraday inputs from the published raw bars and adopted company cache."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime
from math import isfinite
from pathlib import Path

from trader.download.domain.company_source_records import CompanyFinancialScoringObservation
from trader.download.infra.market_history_inputs import MarketPrice, ReadMarketHistory
from trader.infra.sqlite_policy import SQLiteIoPolicy
from trader.recommendation.domain.market.models import MarketQuote
from trader.recommendation.domain.market.research import FinancialReportIsFresh, ProjectCompanyFinancialReport
from trader.recommendation.domain.v8 import V8_WINDOW, V8LocalFinancial, V8Price
from trader.recommendation.infra.market_data.published_company_research import PublishedCompanyResearch
from trader.training.application.research_audit import ReplayCapture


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


def _financial(
    code: str, source: CompanyFinancialScoringObservation, as_of: datetime, maximum_age_days: int,
) -> V8LocalFinancial | None:
    if source.observation.financial.code != code or source.available_at > as_of:
        return None
    report = ProjectCompanyFinancialReport(source.observation.financial, as_of)
    if report is None or not FinancialReportIsFresh(report, as_of, maximum_age_days=maximum_age_days):
        return None
    eps, book, growth = report.basic_eps, report.book_value_per_share, report.revenue_growth_pct
    if eps is None or book is None or growth is None:
        return None
    if eps > 0 and book > 0 and all(isfinite(value) for value in (eps, book, growth)):
        return V8LocalFinancial(code, source.available_at, eps, book, growth)
    return None


def CaptureV8Inputs(
    capture: ReplayCapture, maximum_age_days: int, codes: frozenset[str],
) -> tuple[tuple[MarketQuote, ...], tuple[V8LocalFinancial, ...]]:
    native = capture.native
    cutoff = native.evaluated_at.replace(hour=15, minute=0, second=0, microsecond=0)
    if capture.company is None or capture.company.adopted_at > native.evaluated_at:
        raise ValueError("v8_financial_coverage_short")
    features = {item.quote.code: item for item in native.market_features}
    features.update((item.quote.code, item) for item in native.candidate_features)
    quotes, reports = [], []
    for code in sorted(codes):
        feature = features[code]
        quotes.append(feature.quote)
        scores = feature.d25_financial_scores
        if scores is not None and (report := _financial(code, scores.source, cutoff, maximum_age_days)) is not None:
            reports.append(report)
    return tuple(quotes), tuple(reports)


def ReadV8Financials(
    research: PublishedCompanyResearch, maximum_age_days: int, codes: frozenset[str], as_of: datetime,
) -> tuple[V8LocalFinancial, ...]:
    observations = research.cached(sorted(codes), include_structured=True, as_of=as_of)
    results: list[V8LocalFinancial] = []
    for code, item in observations.items():
        source = item.financial_scoring_observation
        adopted = item.financial_scoring_adopted_at
        if source is None or adopted is None or adopted > as_of:
            continue
        report = _financial(code, source, as_of, maximum_age_days)
        if report is not None:
            results.append(report)
    return tuple(results)
