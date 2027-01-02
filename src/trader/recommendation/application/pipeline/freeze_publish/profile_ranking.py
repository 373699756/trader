"""Publish durable, strategy-isolated Astra orders from the local scoring pass."""

from __future__ import annotations

import logging
import threading
from collections.abc import Callable, Mapping
from dataclasses import dataclass, replace
from datetime import date, datetime
from typing import Protocol

from trader.infra.serialization.canonical_codec import CanonicalDigest
from trader.recommendation.application.pipeline.final_selection.freeze_projection import (
    ProfileShortlist,
    ProjectFreezeQuote,
    ScoredLocalProjection,
)
from trader.recommendation.application.pipeline.freeze_publish.event_stream import UnifiedFreezeEventStream
from trader.recommendation.application.pipeline.freeze_publish.snapshot_publisher import UnifiedFreezeIndex
from trader.recommendation.application.pipeline.policy import RecommendationPolicy
from trader.recommendation.application.ports.runtime import FreezeUnavailableError
from trader.recommendation.application.runtime.gpt_schedule import GptSlot, GptTask
from trader.recommendation.application.runtime.market_selection import GptMarketSelection
from trader.recommendation.application.runtime.schedule import ShanghaiNow
from trader.recommendation.domain.evidence.hotspots import HotspotView
from trader.recommendation.domain.evidence.seat_review import CurrentBoards, ReviewFinding, ReviewSeat, SeatReview
from trader.recommendation.domain.market.eligibility import QuoteStReasons
from trader.recommendation.domain.market.models import MarketQuote
from trader.recommendation.domain.market.price_limit import AtUpperLimit
from trader.recommendation.domain.market.quote_freshness import IsProvisionalClose
from trader.recommendation.domain.market.tomorrow_probability import IsTomorrowClosingQuote
from trader.recommendation.domain.publication.freeze_identity import (
    FreezeItem,
    FreezeOverlay,
    FreezeRiskDisclosure,
    IsShadowFreeze,
    ScoredFreeze,
    VisibleScoredSeats,
)
from trader.recommendation.domain.publication.models import RecommendationAction, ScoredDisposition, Strategy
from trader.recommendation.domain.scoring.profile_identity import ScoringProfileId
from trader.recommendation.domain.selection.gpt_market import SelectionStock
from trader.recommendation.domain.selection.profile_ranking import (
    RankingCandidate,
    RankingDecision,
    RankingGroup,
    RankingLock,
    VerifiedOrder,
)

_LOG = logging.getLogger(__name__)


class RankingJournal(Protocol):
    def save(self, locks: tuple[RankingLock, ...]) -> None: ...

    def read(self, day: date) -> tuple[RankingLock, ...]: ...


class RankingSource(Protocol):
    def select(
        self, slot: GptSlot, strategy: Strategy, groups: tuple[RankingGroup, ...], deadline: float,
    ) -> tuple[RankingDecision, ...]: ...


@dataclass(frozen=True, slots=True)
class _Pool:
    snapshot: str
    items: tuple[FreezeItem, ...]


def _blocked(quote: MarketQuote) -> bool:
    return bool(
        quote.is_suspended or QuoteStReasons(quote) or quote.is_one_price_limit or quote.is_blacklisted
        or quote.has_major_regulatory_risk or any(key.startswith("issuer_risk:") for key in quote.execution_restrictions)
    )


def _refresh(
    freeze: ScoredFreeze, lock: RankingLock, quotes: Mapping[str, MarketQuote],
    projection: ScoredLocalProjection | None = None, blocked: frozenset[str] = frozenset(),
) -> ScoredFreeze:
    if freeze.observed_at < lock.at:
        raise FreezeUnavailableError("ranking_snapshot_stale")
    versions = dict(freeze.input_versions)
    if lock.model != versions.get("score_model") or lock.strategy != freeze.strategy or lock.at.date() != freeze.trade_date:
        raise FreezeUnavailableError("locked_model_mismatch")
    closing = freeze.observed_at.hour >= 15
    items = []
    fresh = {row.code: row for row in freeze.items}
    evaluated = {
        row.code: row for row in projection.stages.local_risk.records if row.code in lock.decision.order
    } if projection is not None else {}
    for item in lock.items:
        quote = quotes.get(item.code)
        usable = (
            quote is not None and quote.price is not None and quote.price > 0
            and quote.source_time <= quote.received_time <= freeze.observed_at
            and quote.source_time.date() == freeze.trade_date and bool(quote.source) and bool(quote.data_version)
            and (not item.name or quote.name.strip() == item.name.strip()) and item.board == quote.board
            and (item.quote is None or quote.source_time >= item.quote.source_time)
        )
        if closing and (
            not usable or quote is None or not IsTomorrowClosingQuote(quote, freeze.trade_date, freeze.observed_at)
            or IsProvisionalClose(quote, freeze.observed_at)
        ):
            raise FreezeUnavailableError(f"{freeze.strategy.value}_closing_evidence_pending")
        current = fresh.get(item.code)
        evaluation = evaluated.get(item.code)
        if current is not None:
            item = replace(
                item, risk_codes=current.risk_codes, risk_details=current.risk_details,
                downside=current.downside, setup_type=current.setup_type,
            )
        elif evaluation is not None:
            facts = evaluation.local_risk_facts
            item = replace(
                item, risk_codes=tuple(fact.risk_code for fact in facts),
                risk_details=tuple(FreezeRiskDisclosure(fact.risk_code, "local", fact.veto) for fact in facts),
            )
        item = replace(item, review_outcome="astra")
        if quote is not None and usable and (closing or (freeze.observed_at - quote.source_time).total_seconds() <= 30):
            item = replace(item, quote=ProjectFreezeQuote(quote))
            if AtUpperLimit(quote):
                item = replace(item, action=RecommendationAction.OBSERVE, reason="upper_price_limit")
            elif _blocked(quote) or item.code in blocked or any(risk.veto_applied for risk in item.risk_details):
                item = replace(item, action=RecommendationAction.OBSERVE, reason="locked_risk")
            elif evaluation is not None and (
                evaluation.execution_gate_reason or evaluation.disposition != ScoredDisposition.PASS
            ):
                item = replace(item, action=RecommendationAction.OBSERVE, reason="locked_risk")
            elif current is not None and current.action != RecommendationAction.EXECUTABLE:
                item = replace(item, action=current.action, reason=current.reason)
        else:
            item = replace(item, action=RecommendationAction.OBSERVE, reason="locked_quote_missing")
        items.append(item)
    versions.update(astra_order=".".join(lock.decision.order), astra_evidence=lock.evidence)
    diagnostics = freeze.selection_diagnostics
    if diagnostics:
        diagnostics = replace(
            diagnostics, selected_executable_count=sum(i.action == RecommendationAction.EXECUTABLE for i in items),
            selected_observation_count=sum(i.action == RecommendationAction.OBSERVE for i in items),
            maximum_final_score=max(item.final_score for item in items), empty_reason=None,
            evaluated_count=diagnostics.evaluated_count if (diagnostics.evaluated_count or 0) >= 6 else None,
        )
    return replace(freeze, input_versions=tuple(versions.items()), items=tuple(items), selection_diagnostics=diagnostics)


class ProfileRankings:
    """Only publish durable results. The scoring path does not wait on API or SQLite I/O."""

    def __init__(self, source: RankingSource, journal: RankingJournal) -> None:
        self._source = source
        self._journal = journal
        self._lock = threading.Lock()
        self._pools: dict[tuple[ScoringProfileId, Strategy], tuple[_Pool, ...]] = {}
        self._orders: dict[tuple[ScoringProfileId, Strategy], RankingLock] = {}
        self._claimed: dict[Strategy, date] = {}

    def restore(self, day: date) -> None:
        self._install(self._journal.read(day))

    def _install(self, locks: tuple[RankingLock, ...]) -> None:
        with self._lock:
            for lock in locks:
                self._orders[lock.decision.profile, lock.strategy] = lock
                self._claimed[lock.strategy] = lock.at.date()

    def project(
        self, profile: ScoringProfileId, freeze: ScoredFreeze, projection: ScoredLocalProjection,
        policy: RecommendationPolicy,
    ) -> ScoredFreeze:
        if freeze.preview_context or IsShadowFreeze(freeze):
            return freeze
        key = profile, freeze.strategy
        with self._lock:
            lock = self._orders.get(key)
        if lock is not None and lock.at.date() == freeze.trade_date:
            quotes: dict[str, MarketQuote] = {}
            features = (*projection.native_input.market_features, *projection.native_input.candidate_features)
            blocked = frozenset(
                row.quote.code for row in features if row.quote.code in lock.decision.order
                and row.quote.source_time <= row.quote.received_time <= freeze.observed_at
                and (_blocked(row.quote) or row.quote.code in policy.hard_filter.blacklist_codes)
            )
            # On identical timestamps retain the directed quote selected by the market cache.
            for quote in (*projection.replay_directed_quotes, *(row.quote for row in features), *projection.replay_market_quotes):
                if quote.code not in lock.decision.order or not quote.source_time <= quote.received_time <= freeze.observed_at:
                    continue
                previous = quotes.get(quote.code)
                if previous is None or (quote.source_time, quote.received_time) > (
                    previous.source_time, previous.received_time,
                ):
                    quotes[quote.code] = quote
            return _refresh(freeze, lock, quotes, projection, blocked)
        if freeze.observed_at.hour == 14 and 48 <= freeze.observed_at.minute <= 50:
            try:
                pool = _Pool(freeze.version, ProfileShortlist(projection, policy))
            except ValueError:
                _LOG.warning("profile shortlist invalid profile=%s strategy=%s", profile, freeze.strategy.value)
                return freeze
            with self._lock:
                self._pools[key] = (*self._pools.get(key, ())[-2:], pool)
        return freeze

    def _groups(
        self, strategy: Strategy, boards: CurrentBoards, stocks: Mapping[str, SelectionStock],
        reviews: tuple[SeatReview, ...], now: datetime, market: GptMarketSelection,
    ) -> tuple[RankingGroup, ...]:
        with self._lock:
            pools = self._pools.copy()
        hints = {
            (row.seat.profile, row.seat.code): row for row in reviews
            if row.status == "pending_verification" and row.seat.strategy == strategy
            and not row.review_only and not row.single_source and row.observed_at.date() == now.date()
        }
        context = market.company(tuple(
            item.code for profile, board in boards if board.strategy == strategy
            for pool in pools.get((profile, strategy), ()) if pool.snapshot == board.version for item in pool.items
        ), now)
        groups = []
        for profile, board in boards:
            if board.strategy != strategy or not 0 <= (now - board.observed_at).total_seconds() <= 30:
                continue
            model = dict(board.input_versions).get("score_model")
            pool = next((p for p in pools.get((profile, strategy), ()) if p.snapshot == board.version), None)
            if not model or not pool or len(pool.items) != 10 or len({item.code for item in pool.items}) != 10:
                continue
            candidates = []
            for item in pool.items:
                stock = stocks.get(item.code)
                if stock is None or item.target_probability is None or item.board != stock.board:
                    break
                entry = RankingCandidate(item, stock, None, context[item.code])
                hint = hints.get((profile, item.code))
                if hint and hint.source in entry.sources and hint.observed_at <= now:
                    entry = replace(entry, earlier=ReviewFinding(item.code, hint.source, hint.summary))
                candidates.append(entry)
            if len(candidates) == 10:
                groups.append(RankingGroup(profile, board.version, model, tuple(candidates), now))
        return tuple(groups)

    def rank(
        self, slot: GptSlot, market: GptMarketSelection, current: Callable[[], CurrentBoards],
        news: HotspotView, reviews: tuple[SeatReview, ...],
    ) -> tuple[RankingLock, ...]:
        now = ShanghaiNow(market.now())
        if slot.task not in (GptTask.RERANK_TOMORROW, GptTask.RERANK_D25) or not slot.can_start(now):
            return ()
        strategy = Strategy.TOMORROW if slot.task == GptTask.RERANK_TOMORROW else Strategy.D25
        deadline = market.monotonic() + (slot.deadline_at - now).total_seconds()
        with self._lock:
            if self._claimed.get(strategy) == now.date():
                return ()
        observed = market.project(now, news)
        if observed is None or any(not code for code, _ in observed.gaps):
            return ()
        groups = self._groups(strategy, current(), {row.code: row for row in observed.eligible}, reviews, now, market)
        if not groups or not slot.can_start(ShanghaiNow(market.now())) or market.monotonic() >= deadline:
            return ()
        # Wait for a usable market cut, then claim once, including failures and timeouts.
        with self._lock:
            if self._claimed.get(strategy) == now.date():
                return ()
            self._claimed[strategy] = now.date()
        decisions = self._source.select(slot, strategy, groups, deadline)
        at = ShanghaiNow(market.now())
        if not decisions or not slot.can_start(at) or market.monotonic() >= deadline:
            return ()
        updated = market.project(at, news)
        if updated is None or any(not code for code, _ in updated.gaps):
            return ()
        latest = {stock.code: stock for stock in updated.eligible}
        models = {p: dict(board.input_versions).get("score_model") for p, board in current() if board.strategy == strategy}
        accepted = []
        for group in groups:
            matches = tuple(row for row in decisions if row.profile == group.profile)
            if len(matches) != 1 or models.get(group.profile) != group.model:
                continue
            decision = matches[0]
            items = VerifiedOrder(group, decision, latest)
            if not items:
                continue
            evidence = CanonicalDigest((slot.task_id, group, decision))
            try:
                accepted.append(RankingLock(strategy, at, group.model, evidence, decision, items))
            except ValueError:
                _LOG.warning("profile ranking rejected profile=%s strategy=%s", group.profile, strategy.value)
        locks = tuple(accepted)
        if locks and market.monotonic() < deadline and slot.can_start(ShanghaiNow(market.now())):
            self._journal.save(locks)
            self._install(locks)
            return locks
        return ()

    def publish(
        self, locks: tuple[RankingLock, ...], indexes: Mapping[ScoringProfileId, UnifiedFreezeIndex],
        market: GptMarketSelection, events: UnifiedFreezeEventStream,
    ) -> None:
        cut = market.capture.read()
        if not cut:
            return
        quotes = {quote.code: quote for quote in cut.batch.raw_quotes}
        for lock in locks:
            profile = lock.decision.profile
            index = indexes[profile]
            current = index.snapshot(lock.strategy).current
            now = ShanghaiNow(market.now())
            if (
                not isinstance(current, ScoredFreeze) or current.is_formal or current.preview_context
                or now.date() != lock.at.date() or now.hour >= 15 or "astra_order" in dict(current.input_versions)
            ):
                continue
            freeze = _refresh(replace(current, observed_at=now, sequence=index.next_scored_sequence), lock, quotes)
            overlay = FreezeOverlay(
                freeze.strategy, freeze.trade_date, freeze.version, now,
                tuple(item.quote for item in freeze.items if item.quote), sequence=freeze.sequence + 1,
            )
            result = index.publish_scored(freeze, overlay, expected_version=current.version)
            if result.accepted and result.event:
                events.publish_committed(result.event, profile=profile)

    def hints(self, boards: CurrentBoards, earlier: tuple[SeatReview, ...]) -> tuple[SeatReview, ...]:
        with self._lock:
            orders = self._orders.copy()
        result: list[SeatReview] = []
        for profile, board in boards:
            order = orders.get((profile, board.strategy))
            if order is None or dict(board.input_versions).get("astra_evidence") != order.evidence:
                result.extend(row for row in earlier if row.seat.profile == profile and row.seat.snapshot == board.version)
                continue
            findings = {row.code: row for row in order.decision.findings}
            for item in VisibleScoredSeats(board):
                row = findings[item.code]
                if row.source:
                    seat = ReviewSeat(profile, board.strategy, board.version, item.rank, item.code)
                    result.append(SeatReview(seat, order.at, "pending_verification", row.source, row.summary))
        return tuple(result)
