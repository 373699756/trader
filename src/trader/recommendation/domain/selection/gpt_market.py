"""An independent daily market denominator and the only fields available to GPT selection."""

from __future__ import annotations

import math
from collections import Counter
from dataclasses import dataclass
from datetime import datetime

from trader.infra.serialization.canonical_codec import CanonicalDigest
from trader.recommendation.domain.candidate.filters import (
    ApplyFilters,
    BoardForCode,
    DefaultFilterRules,
    HardFilterPolicy,
)
from trader.recommendation.domain.evidence.hotspots import HotspotSnapshot, HotspotView
from trader.recommendation.domain.market.eligibility import (
    HasStOrDelistingName,
    IssuerEligibilityBatch,
    IssuerEligibilityReason,
    QuoteStReasons,
)
from trader.recommendation.domain.market.models import Board, FeatureSnapshot, MarketQuote
from trader.recommendation.domain.market.price_limit import AtUpperLimit
from trader.recommendation.domain.market.static import NormalizeStaticIssuer
from trader.recommendation.domain.selection.financials import SelectionFinancials


@dataclass(frozen=True, slots=True)
class SelectionStock:
    code: str
    name: str
    board: Board
    industry: str
    unverified_st: bool
    source: str
    source_time: datetime
    received_time: datetime
    price: float
    pct_change: float
    amount: float
    turnover_rate: float | None
    volume_ratio: float | None
    market_cap: float | None
    report_loss: float | None
    financial_deterioration: float | None
    risk_flags: tuple[str, ...]
    news_sources: tuple[str, ...]
    return_5d: float | None
    return_20d: float | None
    volatility_20d: float | None
    max_drawdown_20d: float | None
    amount_median_20d: float | None
    industry_strength: float | None
    change_5m: float | None
    financials: SelectionFinancials | None = None

    @property
    def quote_id(self) -> str:
        return "quote:" + CanonicalDigest((self.code, self.price, self.source, self.source_time, self.received_time))


@dataclass(frozen=True, slots=True)
class LimitQuote:
    code: str
    name: str
    board: Board
    price: float
    source_time: datetime
    received_time: datetime
    source: str


@dataclass(frozen=True, slots=True)
class SelectionMarket:
    as_of: datetime
    reference: str
    total: int
    eligible: tuple[SelectionStock, ...]
    excluded: tuple[tuple[str, str], ...]
    gaps: tuple[tuple[str, str], ...]
    news_status: str
    news: HotspotSnapshot | None
    limit_quotes: tuple[LimitQuote, ...] = ()

    @property
    def complete(self) -> bool:
        return not self.gaps and self.total > 0 and len(self.eligible) + len(self.excluded) == self.total

    @property
    def digest(self) -> str:
        return CanonicalDigest(self)


def _finite(value: float | None) -> float | None:
    return value if value is not None and math.isfinite(value) else None


def _same_observation(raw: MarketQuote, projected: MarketQuote) -> bool:
    # Company and exchange restrictions may be added when assembling the feature.
    return (
        raw.code == projected.code and raw.name == projected.name and raw.source == projected.source
        and raw.source_time == projected.source_time and raw.received_time == projected.received_time
        and raw.data_version == projected.data_version and raw.price == projected.price
        and raw.pct_change == projected.pct_change and raw.amount == projected.amount
    )


def _valid_news(view: HotspotView, as_of: datetime) -> HotspotSnapshot | None:
    news = view.snapshot
    if (
        view.status != "current" or news is None or news.updated_at.utcoffset() is None
        or news.updated_at > as_of or news.updated_at.date() != as_of.date()
    ):
        return None
    return news


def ProjectSelectionMarket(
    eligibility: IssuerEligibilityBatch, features: tuple[FeatureSnapshot, ...], raw_quotes: tuple[MarketQuote, ...],
    *, observed_at: datetime, as_of: datetime, news: HotspotView, policy: HardFilterPolicy,
    max_age_seconds: float, declared_count: int, valid_cut: bool,
    issuer_exclusions: tuple[tuple[str, IssuerEligibilityReason], ...],
) -> SelectionMarket:
    """Explain every issuer before applying any strategy or model-specific input requirements."""
    population = eligibility.population
    if population is None:
        return SelectionMarket(as_of, "", declared_count, (), (), (("", "missing_population"),), "unavailable", None)
    reference = population.reference
    records = reference.records
    gaps: list[tuple[str, str]] = []
    if not records or len(records) != declared_count or len(records) != eligibility.input_count:
        gaps.append(("", "population_count_mismatch"))
    if (
        reference.source_time.utcoffset() is None or reference.source_time > observed_at or observed_at > as_of
        or observed_at.date() != as_of.date() or not valid_cut
    ):
        gaps.append(("", "invalid_market_cut"))
    counts = Counter(item.code for item in records)
    quote_counts = Counter(item.code for item in raw_quotes)
    by_code = {item.quote.code: item for item in features}
    quotes = {item.code: item for item in raw_quotes}
    for code in sorted((quotes.keys() | by_code.keys()) - counts.keys()):
        gaps.append((code, "outside_population"))
    exclusions = {code: reason.value for code, reason in issuer_exclusions}
    exclusions.update(population.exclusions)
    candidates: list[SelectionStock] = []
    excluded: list[tuple[str, str]] = []
    limit_quotes: list[LimitQuote] = []
    briefing = _valid_news(news, as_of)
    rules = DefaultFilterRules(max_age_seconds=max_age_seconds, policy=policy)
    for issuer in sorted(records, key=lambda record: record.code):
        code = issuer.code
        if NormalizeStaticIssuer(issuer) is None or counts[code] != 1:
            gaps.append((code, "invalid_or_duplicate_issuer"))
            continue
        if quote_counts[code] > 1:
            gaps.append((code, "duplicate_quote"))
            continue
        if code in exclusions:
            excluded.append((code, exclusions[code]))
            continue
        if issuer.is_st or HasStOrDelistingName(issuer.name):
            excluded.append((code, "st_or_delisting"))
            continue
        if issuer.is_blacklisted or code in policy.blacklist_codes:
            excluded.append((code, "blacklisted"))
            continue
        if code in population.pending:
            gaps.append((code, "static_qualification_pending"))
            continue
        quote = quotes.get(code)
        if quote is None:
            gaps.append((code, "missing_quote"))
            continue
        if QuoteStReasons(quote):
            excluded.append((code, "st_or_delisting"))
            continue
        if quote.is_suspended:
            excluded.append((code, "suspended"))
            continue
        feature = by_code.get(code)
        if (
            feature is None or feature.preview_context is not None or feature.observed_at.utcoffset() is None
            or feature.observed_at > observed_at
        ):
            gaps.append((code, "missing_projection"))
            continue
        if (
            not _same_observation(quote, feature.quote)
            or quote.source_time.utcoffset() is None or quote.received_time.utcoffset() is None
            or not quote.source_time <= quote.received_time <= observed_at or not quote.source.strip()
            or not quote.name.strip() or quote.name.strip() != issuer.name.strip()
        ):
            gaps.append((code, "invalid_quote_identity"))
            continue
        quote = feature.quote
        result = ApplyFilters(feature, rules, now=as_of)
        if result.reasons:
            excluded.append((code, result.reasons[0].filter_code))
            if (
                quote.price is not None and AtUpperLimit(quote)
                and issuer.board is quote.board and quote.board is BoardForCode(code)
                and (as_of - quote.source_time).total_seconds() <= max_age_seconds
            ):
                limit_quotes.append(LimitQuote(
                    code, quote.name, quote.board, quote.price, quote.source_time, quote.received_time, quote.source,
                ))
            continue
        if result.deferred:
            gaps.append((code, result.deferred[0].filter_code))
            continue
        if (
            result.board is Board.UNSUPPORTED or result.board is not BoardForCode(code)
            or issuer.board is not result.board or quote.price is None or quote.amount is None or quote.pct_change is None
        ):
            gaps.append((code, "unsupported_market_identity"))
            continue
        news_sources = tuple(sorted({
            stock.source_url for theme in briefing.themes for stock in theme.stocks
            if stock.code == code and stock.name == quote.name and stock.source_url == theme.source_url
        })) if briefing is not None else ()
        candidates.append(SelectionStock(
            code, quote.name, result.board, quote.industry, code in population.unverified_st,
            quote.source, quote.source_time, quote.received_time, quote.price, quote.pct_change, quote.amount,
            _finite(quote.turnover_rate), _finite(quote.volume_ratio), _finite(quote.market_cap),
            _finite(feature.values.get("latest_disclosed_report_loss")), _finite(feature.values.get("financial_deterioration")),
            tuple(flag.filter_code for flag in result.optional_flags), news_sources,
            _finite(feature.values.get("return_5d")), _finite(feature.values.get("return_20d")),
            _finite(feature.values.get("volatility_20d")), _finite(feature.values.get("max_drawdown_20d")),
            _finite(feature.values.get("amount_median_20d")), _finite(feature.values.get("industry_strength")),
            _finite(quote.change_5m),
        ))
    return SelectionMarket(
        as_of, reference.data_version, declared_count, tuple(candidates), tuple(excluded), tuple(gaps),
        "current" if briefing is not None else "unavailable", briefing, tuple(limit_quotes),
    )
