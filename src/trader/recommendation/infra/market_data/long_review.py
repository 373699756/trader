"""Read one Long review from the already adopted market inputs."""

from __future__ import annotations

import math
from bisect import bisect_left
from collections.abc import Mapping
from dataclasses import dataclass, replace
from datetime import date, datetime
from types import MappingProxyType

from trader.download.domain.prepared_reference import PreparedReference
from trader.recommendation.application.runtime.schedule import FREEZE_TIME, SHANGHAI, ShanghaiNow
from trader.recommendation.domain.market.eligibility import (
    HasStOrDelistingName,
    IsPermanentExclusionReason,
)
from trader.recommendation.domain.market.long_review import (
    EvaluateLongReview,
    HasLongQuoteExclusion,
    LongPeerMultiples,
    LongReview,
    LongReviewInput,
    WithPeerComparison,
)
from trader.recommendation.domain.market.models import MarketQuote
from trader.recommendation.domain.market.quote_freshness import IsProvisionalClose
from trader.recommendation.domain.market.research import LongResearchPolicy, ResearchObservation
from trader.recommendation.domain.publication.long_groups import LongWatchItemDefinition
from trader.recommendation.infra.market_data.market_feature_service import MarketFeatureService
from trader.recommendation.infra.market_data.trading_calendar import MeasureCalendarCoverage


@dataclass(frozen=True, slots=True)
class _Session:
    close_at: datetime
    basis_at: datetime


def _session(reference: PreparedReference | None, now: datetime) -> _Session | None:
    if reference is None or MeasureCalendarCoverage(reference, now).state == "unavailable":
        return None
    dates = reference.open_dates
    index = bisect_left(dates, now.date())
    if index == len(dates):
        return None
    trading_today = dates[index] == now.date()
    if not trading_today or now.time() < FREEZE_TIME:
        index -= 1
    if index < 0:
        return None
    close = datetime.combine(dates[index], FREEZE_TIME, SHANGHAI)
    # The paired history reader requires a trading day, including on weekends.
    return _Session(close, now if trading_today else close)


def _closing_quote(quote: MarketQuote | None, close_at: datetime) -> float | None:
    if quote is None or quote.is_suspended or quote.price is None:
        return None
    source = ShanghaiNow(quote.source_time)
    if (
        source.date() != close_at.date() or source < close_at or quote.received_time < close_at
        or IsProvisionalClose(quote, close_at) or not math.isfinite(quote.price) or quote.price <= 0
    ):
        return None
    return quote.price


@dataclass(frozen=True, slots=True)
class _ReviewBatch:
    now: datetime
    reference: PreparedReference | None
    session: _Session | None
    history_identity: str
    company_identity: str | None
    exclusions: frozenset[str] | None
    quote_exclusions: frozenset[str]
    quotes: Mapping[str, MarketQuote]

    def excluded(self, code: str, index: int | None) -> bool:
        if code in self.quote_exclusions or (self.exclusions is not None and code in self.exclusions):
            return True
        quote = self.quotes.get(code)
        if quote is not None and HasLongQuoteExclusion(quote):
            return True
        if self.reference is None or index is None:
            return False
        stock = self.reference.official_universe[index]
        return (
            HasStOrDelistingName(stock.name)
            or self.reference.st_evidence[index].status == "ever_st"
            or (stock.delisted_on is not None and stock.delisted_on <= self.now.date())
        )

    def inputs(
        self, item: LongWatchItemDefinition, observation: ResearchObservation | None, price: float | None,
    ) -> LongReviewInput:
        checked = unknown = False
        index = None
        if self.reference is not None:
            stocks = self.reference.official_universe
            position = bisect_left(stocks, item.code, key=lambda stock: stock.code)
            if position < len(stocks) and stocks[position].code == item.code:
                index = position
                listed_by = self.session.close_at.date() if self.session is not None else self.now.date()
                checked = self.exclusions is not None and stocks[index].listed_on <= listed_by
                unknown = self.reference.st_evidence[index].status == "unknown"
        return LongReviewInput(
            item=item, observed_at=self.now, observation=observation,
            close_date=self.session.close_at.date() if self.session is not None and price is not None else None,
            close_price=price, issuer_checked=checked, st_unknown=unknown,
            excluded=self.excluded(item.code, index), quote=self.quotes.get(item.code),
        )


class LongReviewSource:
    """Batch the fixed list first. Only passing rows need a peer population."""

    def __init__(self, market: MarketFeatureService, policy: LongResearchPolicy) -> None:
        self._market = market
        self._policy = policy

    def review(
        self,
        items: tuple[LongWatchItemDefinition, ...],
        quotes: Mapping[str, MarketQuote],
        observed_at: datetime,
        *,
        quote_exclusions: frozenset[str] = frozenset(),
    ) -> Mapping[str, LongReview]:
        if not items:
            return MappingProxyType({})
        now = ShanghaiNow(observed_at)
        reference = self._market.references.reference()
        if reference is not None and reference.checked_at > now:
            reference = None
        adoption = self._market.research.replay_adoption()
        eligibility = self._market.eligibility.cached_view(now)
        batch = _ReviewBatch(
            now=now, reference=reference, session=_session(reference, now),
            history_identity=self._market.history.loaded_identity,
            company_identity=(
                adoption.publication if adoption is not None and adoption.observed_at <= now
                and adoption.adopted_at <= now else None
            ),
            exclusions=(
                frozenset(code for code, reason in eligibility.known_reasons if IsPermanentExclusionReason(reason))
                if eligibility is not None else None
            ),
            quote_exclusions=quote_exclusions,
            quotes=MappingProxyType({
                code: quote for code, quote in quotes.items()
                if quote.code == code and quote.source_time.utcoffset() is not None
                and quote.received_time.utcoffset() is not None and quote.source_time <= now and quote.received_time <= now
            }),
        )
        codes = tuple(item.code for item in items)
        observations = self._observations(codes, batch)
        prices = self._prices(codes, batch)
        reviews = {
            item.code: EvaluateLongReview(
                batch.inputs(item, observations.get(item.code), prices.get(item.code)), self._policy,
            )
            for item in items
        }
        if any(review.status == "pass" for review in reviews.values()):
            try:
                self._compare_peers(batch, reviews, observations, prices)
            except (OSError, RuntimeError, ValueError):
                # Optional peer data cannot invalidate the fixed list's own evidence.
                for code, review in reviews.items():
                    if review.status == "pass" and not review.peer_count:
                        reviews[code] = replace(review, reasons=(*review.reasons, "同业估值资料暂不可用"))
        return MappingProxyType(reviews)

    def _observations(self, codes: tuple[str, ...], batch: _ReviewBatch) -> dict[str, ResearchObservation]:
        if not codes or batch.company_identity is None:
            return {}
        rows = self._market.research.cached(codes, include_structured=True, as_of=batch.now)
        return {
            code: row for code, row in rows.items()
            if row.data_version == batch.company_identity
        }

    def _prices(self, codes: tuple[str, ...], batch: _ReviewBatch) -> dict[str, float]:
        session = batch.session
        if not codes or session is None:
            return {}
        bases = self._market.history.price_bases(codes, session.basis_at)
        # Preview may bind the completed session itself instead of today's trading day.
        basis_days = (session.basis_at.date(), session.close_at.date())
        prices: dict[str, float] = {}
        for code in codes:
            basis = bases.get(code)
            if (
                basis is not None and basis.market_trade_date in basis_days
                and basis.source_identity == batch.history_identity
            ):
                for anchor in basis.anchors:
                    if anchor.trade_date == session.close_at.date():
                        prices[code] = anchor.raw_close
            if code not in prices:
                price = _closing_quote(batch.quotes.get(code), session.close_at)
                if price is not None:
                    prices[code] = price
        return prices

    def _compare_peers(
        self, batch: _ReviewBatch, reviews: dict[str, LongReview],
        observations: dict[str, ResearchObservation], prices: dict[str, float],
    ) -> None:
        reference = batch.reference
        if reference is None or reference.industry_version is None or batch.session is None:
            return
        day = batch.session.close_at.date()
        stocks = reference.official_universe
        industries = self._market.references.model_industries(tuple(stock.code for stock in stocks))
        if self._market.references.reference() is not reference:
            return
        groups: dict[tuple[str, date], list[str]] = {}
        for code, review in reviews.items():
            industry = industries.get(code)
            if (
                review.status == "pass" and review.report_date is not None
                and industry is not None and industry.effective_date <= day
            ):
                groups.setdefault((industry.industry_id, review.report_date), []).append(code)
        if not groups:
            return
        members: dict[str, list[str]] = {industry_id: [] for industry_id, _ in groups}
        for index, stock in enumerate(stocks):
            industry = industries.get(stock.code)
            if (
                industry is not None and industry.industry_id in members and industry.effective_date <= day
                and stock.listed_on <= day and not batch.excluded(stock.code, index)
            ):
                members[industry.industry_id].append(stock.code)
        others = tuple(code for codes in members.values() for code in codes if code not in reviews)
        observations.update(self._observations(others, batch))
        prices.update(self._prices(others, batch))
        for (industry_id, report_date), targets in groups.items():
            multiples = {}
            for code in members[industry_id]:
                if code not in observations or code not in prices:
                    continue
                pair = LongPeerMultiples(
                    code, observations[code], batch.now, report_date, prices[code], self._policy,
                )
                if pair is not None:
                    multiples[code] = pair
            for code in targets:
                peers = tuple(pair for other, pair in multiples.items() if other != code)
                reviews[code] = WithPeerComparison(reviews[code], industries[code].display_name, peers)


__all__ = ["LongReviewSource"]
