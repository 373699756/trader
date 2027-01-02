"""Evidence and quote checks for the shared daily market briefing."""

from __future__ import annotations

import math
import re
from collections import Counter
from dataclasses import dataclass
from datetime import datetime
from typing import Literal

from trader.recommendation.domain.candidate.filters import BoardForCode
from trader.recommendation.domain.market.eligibility import HistoricalStEligibilitySnapshot, QuoteStReasons
from trader.recommendation.domain.market.models import Board, MarketQuote
from trader.recommendation.domain.market.price_limit import AtUpperLimit

HOTSPOT_SOURCE_DOMAINS = ("sse.com.cn", "szse.cn", "cninfo.com.cn", "csrc.gov.cn")


@dataclass(frozen=True, slots=True)
class NewsEvidence:
    """Original event and directly named issuers verified independently of model output."""

    event_id: str
    topic: str
    source_url: str
    published_at: datetime
    verified_at: datetime
    subject_codes: tuple[str, ...]
    is_original: bool

    def __post_init__(self) -> None:
        if (
            not self.event_id.strip() or not self.topic.strip()
            or not re.fullmatch(r"https://[a-zA-Z0-9.-]+(?::443)?(?:/[^\s\\]*)?", self.source_url)
            or self.published_at.utcoffset() is None or self.verified_at.utcoffset() is None
            or self.published_at > self.verified_at
            or any(not re.fullmatch("[0-9]{6}", code) for code in self.subject_codes)
        ):
            raise ValueError("invalid_news_evidence")


@dataclass(frozen=True, slots=True)
class NewsContext:
    """Only the externally qualified market population is admissible here."""

    evidence: tuple[NewsEvidence, ...]
    eligible_quotes: tuple[MarketQuote, ...]
    historical_st: HistoricalStEligibilitySnapshot
    hard_exclusions: frozenset[str]
    max_quote_age_seconds: float

    def __post_init__(self) -> None:
        if not math.isfinite(self.max_quote_age_seconds) or self.max_quote_age_seconds <= 0:
            raise ValueError("invalid_news_quote_age")


@dataclass(frozen=True, slots=True)
class HotspotStock:
    code: str
    name: str
    source_url: str


@dataclass(frozen=True, slots=True)
class HotspotTheme:
    name: str
    source_url: str
    stocks: tuple[HotspotStock, ...]


@dataclass(frozen=True, slots=True)
class HotspotBriefing:
    themes: tuple[HotspotTheme, ...]
    judgment: str
    risk: str


@dataclass(frozen=True, slots=True)
class HotspotSnapshot:
    updated_at: datetime
    themes: tuple[HotspotTheme, ...]
    judgment: str
    risk: str


@dataclass(frozen=True, slots=True)
class HotspotView:
    status: Literal["current", "stale", "unavailable"]
    snapshot: HotspotSnapshot | None
    reason: str = ""


def _eligible(quote: MarketQuote, context: NewsContext, now: datetime) -> bool:
    return (
        quote.code.isascii() and BoardForCode(quote.code) is not Board.UNSUPPORTED
        and context.historical_st.eligible(quote.code) and quote.code not in context.hard_exclusions
        and not QuoteStReasons(quote) and not quote.is_suspended and not quote.is_blacklisted
        and not quote.is_one_price_limit and not AtUpperLimit(quote) and not quote.has_major_regulatory_risk
        and not quote.execution_restrictions and quote.cross_source_verified
        and quote.price is not None and math.isfinite(quote.price) and quote.price > 0
        and quote.amount is not None and math.isfinite(quote.amount) and quote.amount > 0
        and quote.source_time.utcoffset() is not None and quote.received_time.utcoffset() is not None
        and quote.source_time <= quote.received_time <= now
        and quote.source_time.astimezone(now.tzinfo).date() == now.date()
        and (now - quote.source_time).total_seconds() <= context.max_quote_age_seconds
    )


def VerifyHotspots(
    briefing: HotspotBriefing, context: NewsContext, *, retrieved_urls: tuple[str, ...],
    now: datetime, stock_limit: int,
) -> HotspotSnapshot | None:
    """An unverified stock never invalidates a separately supported theme."""
    if now.utcoffset() is None or not 0 <= stock_limit <= 2:
        raise ValueError("invalid_news_context")
    urls = frozenset(retrieved_urls)
    source_counts = Counter(item.source_url for item in context.evidence)
    sources = {
        item.source_url: item for item in context.evidence
        if item.is_original is True and item.source_url in urls
        and source_counts[item.source_url] == 1 and item.verified_at <= now
        and item.published_at.astimezone(now.tzinfo).date() == now.date()
    }
    counts = Counter(quote.code for quote in context.eligible_quotes)
    names = {
        quote.code: quote.name for quote in context.eligible_quotes
        if counts[quote.code] == 1 and _eligible(quote, context, now)
    }
    seen_codes: set[str] = set()
    seen_events: set[str] = set()
    themes: list[HotspotTheme] = []
    for theme in briefing.themes:
        evidence = sources.get(theme.source_url)
        if evidence is None or evidence.event_id in seen_events:
            continue
        seen_events.add(evidence.event_id)
        stocks: list[HotspotStock] = []
        for stock in theme.stocks:
            if len(seen_codes) >= stock_limit:
                break
            direct = sources.get(stock.source_url)
            if (
                direct is None or direct.topic != evidence.topic or direct.event_id != evidence.event_id
                or stock.code not in direct.subject_codes
                or stock.code in seen_codes or names.get(stock.code) != stock.name
            ):
                continue
            seen_codes.add(stock.code)
            stocks.append(stock)
        themes.append(HotspotTheme(evidence.topic, evidence.source_url, tuple(stocks)))
    if not themes:
        return None
    return HotspotSnapshot(now, tuple(themes), briefing.judgment, briefing.risk)


__all__ = [
    "HOTSPOT_SOURCE_DOMAINS", "HotspotBriefing", "HotspotSnapshot", "HotspotStock", "HotspotTheme", "HotspotView",
    "NewsContext", "NewsEvidence", "VerifyHotspots",
]
