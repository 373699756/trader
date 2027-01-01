"""Publish independent intraday originals. Delivery reads only the committed in-memory view."""

from __future__ import annotations

import math
import threading
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import date, datetime
from typing import Protocol

from trader.infra.serialization.canonical_codec import CanonicalDigest
from trader.recommendation.application.runtime.gpt_schedule import GptDayPolicy, GptSlot
from trader.recommendation.application.runtime.market_selection import (
    FinalSelection,
    GptMarketSelection,
    MarketScan,
    SelectionInput,
    SelectionViolation,
)
from trader.recommendation.application.runtime.schedule import ShanghaiNow
from trader.recommendation.domain.candidate.filters import BoardForCode
from trader.recommendation.domain.evidence.hotspots import HotspotView
from trader.recommendation.domain.market.quote_freshness import MAX_CANDIDATE_QUOTE_AGE_SECONDS
from trader.recommendation.domain.publication.models import Strategy
from trader.recommendation.domain.selection.originals import OriginalSeat, SelectionOriginal, SelectionView

_TARGETS = (Strategy.TOMORROW, Strategy.D25)


class SelectionUnavailable(Exception):
    """The selection journal cannot confirm a task or a committed original."""


@dataclass(frozen=True, slots=True)
class SelectionDay:
    attempted: frozenset[str] = frozenset()
    scan: MarketScan | None = None
    finals: tuple[FinalSelection, ...] = ()
    originals: tuple[SelectionOriginal, ...] = ()
    invalid_originals: frozenset[Strategy] = frozenset()

    def final(self, strategy: Strategy) -> FinalSelection | None:
        return next((item for item in self.finals if item.strategy is strategy), None)


class SelectionJournal(Protocol):
    def read(self, day: date) -> SelectionDay: ...

    def claim(self, slot: GptSlot) -> bool: ...

    def finish(self, slot: GptSlot, result: MarketScan | FinalSelection) -> None: ...

    def save(self, original: SelectionOriginal) -> bool: ...


def _cut(local: datetime, minute: int) -> datetime:
    return local.replace(hour=minute // 60, minute=minute % 60, second=0, microsecond=0)


def _eligible_final(scan: MarketScan, final: FinalSelection, cutoff: datetime) -> bool:
    if (
        not scan.complete or scan.market is None or scan.completed_at is None or final.completed_at is None
        or not scan.market.as_of <= scan.completed_at <= final.completed_at < cutoff
        or scan.market.as_of.date() != cutoff.date() or final.scan_digest != CanonicalDigest(scan)
        or final.strategy not in _TARGETS or final.reply.error or not final.reply.model
        or final.news_status not in {"current", "unavailable"}
        or tuple(item.code for item in final.stocks) != tuple(choice.code for choice in final.reply.choices)
    ):
        return False
    request = SelectionInput(final.task_id, final.completed_at, final.stocks, None, scan.market.top_k, final.strategy)
    if SelectionViolation(request, final.reply.choices):
        return False
    nominees = {
        choice.code for batch in scan.batches for choice in batch.reply.choices if choice.strategy is final.strategy
    }
    return all(
        stock.code in scan.market.eligible
        and (stock.code in nominees or (bool(stock.news_sources) and final.news_status == "current"))
        for stock in final.stocks
    )


def VerifyOriginal(original: SelectionOriginal, scan: MarketScan, final: FinalSelection) -> bool:
    """Enforce the same proposal and evidence bindings on both creation and recovery."""
    if (
        not _eligible_final(scan, final, original.published_at) or scan.market is None
        or original.strategy is not final.strategy or original.news_status != final.news_status
        or original.scan_digest != final.scan_digest or original.final_digest != CanonicalDigest(final)
        or original.market_digest != scan.market.digest or original.final_input_digest != final.input_digest
        or original.scan_model != scan.batches[0].reply.model or original.final_model != final.reply.model
        or original.total != scan.market.total or original.eligible != len(scan.market.eligible)
        or original.covered != len(scan.covered_codes) or original.batch_count != len(scan.batches)
        or len(original.seats) != len(final.stocks)
    ):
        return False
    for seat, stock, choice in zip(original.seats, final.stocks, final.reply.choices, strict=True):
        if (
            seat.rank != choice.rank or seat.code != stock.code or seat.name != stock.name
            or seat.board is not stock.board or seat.board is not BoardForCode(seat.code)
            or seat.unverified_st is not stock.unverified_st
            or seat.reason != choice.reason or seat.risk != choice.risk or seat.source != choice.source
            or not seat.quote_source.strip() or not math.isfinite(seat.price) or seat.price <= 0
            or not seat.source_time <= seat.received_time <= original.published_at
            or (original.published_at - seat.source_time).total_seconds() > MAX_CANDIDATE_QUOTE_AGE_SECONDS
            or seat.evidence_digest != CanonicalDigest((choice, stock))
        ):
            return False
    return True


class _Projection:
    def __init__(self) -> None:
        self.read_lock = threading.Lock()
        self.refresh_lock = threading.Lock()
        self.view: SelectionView | None = None

    def read(self, day: date) -> SelectionView:
        with self.read_lock:
            if self.view is not None and self.view.trade_date == day:
                return self.view
            return SelectionView(day, errors=tuple((target, "no_original") for target in _TARGETS))

    def update(self, snapshot: SelectionView) -> SelectionView:
        with self.read_lock:
            if self.view is None or self.view.trade_date <= snapshot.trade_date:
                self.view = snapshot
        return snapshot


@dataclass(frozen=True, slots=True)
class SelectionOriginals:
    schedule: GptDayPolicy
    journal: SelectionJournal
    selection: GptMarketSelection
    now: Callable[[], datetime]
    is_trading_day: Callable[[date], bool]
    is_primary: Callable[[], bool]
    enabled: bool
    _projection: _Projection = field(default_factory=_Projection, repr=False)

    def read(self) -> SelectionView:
        return self._projection.read(ShanghaiNow(self.now()).date())

    def restore(self) -> SelectionView:
        with self._projection.refresh_lock:
            return self._refresh(ShanghaiNow(self.now()))

    def _refresh(self, local: datetime, failure: tuple[Strategy, str] | None = None) -> SelectionView:
        day = local.date()
        try:
            snapshot = self.journal.read(day)
        except SelectionUnavailable:
            return self._projection.update(SelectionView(day, errors=tuple(
                (target, "journal_unavailable") for target in _TARGETS
            )))
        cutoff = _cut(local, self.schedule.publish_time)
        valid = tuple(
            original for original in snapshot.originals if original.published_at == cutoff and cutoff <= local
        )
        # Publication evidence is checked per target and is absent from the final-selection receipt.
        previous = self._projection.read(day).errors
        errors: list[tuple[Strategy, str]] = []
        for target in _TARGETS:
            if any(item.strategy is target for item in valid):
                continue
            final = snapshot.final(target)
            reason = final.reply.error if final else snapshot.scan.error if snapshot.scan else ""
            if not reason and final is not None and local >= cutoff and (target, "evidence_unavailable") in previous:
                reason = "evidence_unavailable"
            if target in snapshot.invalid_originals:
                reason = "journal_unavailable"
            if failure is not None and target is failure[0]:
                reason = failure[1]
            errors.append((target, reason or "no_original"))
        return self._projection.update(SelectionView(day, valid, tuple(errors)))

    def publish(self, strategy: Strategy) -> SelectionView:
        if strategy not in _TARGETS:
            raise ValueError("invalid_selection_target")
        with self._projection.refresh_lock:
            local = ShanghaiNow(self.now())
            cutoff = _cut(local, self.schedule.publish_time)
            if (
                not self.enabled or not self.is_primary() or not self.is_trading_day(local.date())
                or local.replace(second=0, microsecond=0) != cutoff
            ):
                return self._refresh(local)
            try:
                snapshot = self.journal.read(local.date())
                if strategy in snapshot.invalid_originals or any(item.strategy is strategy for item in snapshot.originals):
                    return self._refresh(local)
                final, scan = snapshot.final(strategy), snapshot.scan
                if scan is None or final is None or not _eligible_final(scan, final, cutoff):
                    return self._refresh(local)
                original = self._build(cutoff, scan, final)
                if original is None:
                    return self._refresh(local, (strategy, "evidence_unavailable"))
                if self.is_primary() and ShanghaiNow(self.now()).replace(second=0, microsecond=0) == cutoff:
                    self.journal.save(original)
            except SelectionUnavailable:
                return self._refresh(local, (strategy, "journal_unavailable"))
            return self._refresh(local)

    def _build(self, cutoff: datetime, scan: MarketScan, final: FinalSelection) -> SelectionOriginal | None:
        # A single read of the already observed market. No quote acquisition or reranking.
        market = self.selection.project(cutoff, HotspotView("unavailable", None))
        if market is None or not market.complete or scan.market is None or market.reference != scan.market.reference:
            return None
        quotes = {item.code: item for item in market.eligible}
        seats: list[OriginalSeat] = []
        for choice, stock in zip(final.reply.choices, final.stocks, strict=True):
            current = quotes.get(choice.code)
            if current is None or current.name != stock.name or current.board is not stock.board:
                return None
            seats.append(OriginalSeat(
                choice.rank, current.code, current.name, current.board, choice.reason, choice.risk, choice.source,
                current.price, current.source_time, current.received_time, current.source, CanonicalDigest((choice, stock)),
                stock.unverified_st,
            ))
        original = SelectionOriginal(
            final.strategy, cutoff, scan.batches[0].reply.model, final.reply.model, final.news_status,
            scan.market.total, len(scan.market.eligible), len(scan.covered_codes), len(scan.batches),
            scan.market.digest, final.input_digest, final.scan_digest, CanonicalDigest(final), tuple(seats),
        )
        return original if VerifyOriginal(original, scan, final) else None
