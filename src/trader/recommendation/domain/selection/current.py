"""Attach later quotes without amending or filling any original GPT seat."""

from __future__ import annotations

import math
from collections import Counter
from dataclasses import dataclass
from datetime import datetime
from typing import Literal

from trader.recommendation.domain.evidence.hotspots import HotspotView
from trader.recommendation.domain.evidence.seat_review import SeatReview
from trader.recommendation.domain.market.models import MarketQuote
from trader.recommendation.domain.market.price_limit import AtUpperLimit
from trader.recommendation.domain.selection.originals import SelectionView


@dataclass(frozen=True, slots=True)
class ResearchQuote:
    quote: MarketQuote
    freshness: Literal["current", "stale"]
    unverified_st: bool

    @property
    def at_upper_limit(self) -> bool:
        return AtUpperLimit(self.quote)


@dataclass(frozen=True, slots=True)
class ResearchCurrent:
    selection: SelectionView
    quotes: tuple[ResearchQuote, ...] = ()
    reviews: tuple[SeatReview, ...] = ()


@dataclass(frozen=True, slots=True)
class ResearchStatus:
    enabled: bool
    primary: bool
    throughput_verified: bool
    news: HotspotView
    selection: SelectionView
    market_scan_time: int
    final_selection_time: int
    publish_time: int
    request_cutoff: int


def AttachResearchQuotes(
    selection: SelectionView, quotes: tuple[MarketQuote, ...], *, now: datetime,
    observed_at: datetime, unverified_st: frozenset[str], max_age_seconds: float, fallback: bool,
) -> ResearchCurrent:
    seats = {seat.code: seat for original in selection.originals for seat in original.seats}
    if not seats or observed_at > now or observed_at.astimezone(now.tzinfo).date() != selection.trade_date:
        return ResearchCurrent(selection)
    relevant = tuple(quote for quote in quotes if quote.code in seats)
    counts = Counter(quote.code for quote in relevant)
    visible: list[ResearchQuote] = []
    for quote in relevant:
        seat = seats[quote.code]
        if (
            counts[quote.code] != 1 or quote.name != seat.name or quote.board is not seat.board
            or quote.price is None or not math.isfinite(quote.price) or quote.price <= 0
            or quote.source_time.utcoffset() is None or quote.received_time.utcoffset() is None
            or not seat.source_time <= quote.source_time <= quote.received_time <= observed_at
            or quote.source_time.astimezone(now.tzinfo).date() != selection.trade_date
        ):
            continue
        stale = fallback or (now - quote.source_time).total_seconds() > max_age_seconds
        visible.append(ResearchQuote(quote, "stale" if stale else "current", quote.code in unverified_st))
    return ResearchCurrent(selection, tuple(visible))


__all__ = ["AttachResearchQuotes", "ResearchCurrent", "ResearchQuote", "ResearchStatus"]
