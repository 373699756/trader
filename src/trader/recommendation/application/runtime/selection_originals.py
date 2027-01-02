"""Publish independent intraday originals. Delivery reads only the committed in-memory view."""

from __future__ import annotations

import math
import threading
from collections.abc import Callable
from dataclasses import dataclass, field, replace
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
from trader.recommendation.application.runtime.schedule import FREEZE_TIME, ShanghaiNow
from trader.recommendation.domain.candidate.filters import BoardForCode
from trader.recommendation.domain.evidence.hotspots import HotspotView
from trader.recommendation.domain.market.price_limit import AtUpperLimit
from trader.recommendation.domain.market.quote_freshness import MAX_CANDIDATE_QUOTE_AGE_SECONDS, IsProvisionalCloseTime
from trader.recommendation.domain.publication.models import Strategy
from trader.recommendation.domain.selection.originals import (
    OriginalSeat,
    SeatQuote,
    SelectionClose,
    SelectionOriginal,
    SelectionView,
)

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
    closes: tuple[SelectionClose, ...] = ()
    invalid_closes: frozenset[Strategy] = frozenset()

    def final(self, strategy: Strategy) -> FinalSelection | None:
        return next((item for item in self.finals if item.strategy is strategy), None)


class SelectionJournal(Protocol):
    def read(self, day: date) -> SelectionDay: ...

    def claim(self, slot: GptSlot) -> bool: ...

    def finish(self, slot: GptSlot, result: MarketScan | FinalSelection) -> None: ...

    def save(self, original: SelectionOriginal) -> bool: ...

    def save_close(self, close: SelectionClose) -> bool: ...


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


def _valid_price(seat: OriginalSeat | SeatQuote, observed_at: datetime) -> bool:
    return (
        bool(seat.quote_source.strip()) and math.isfinite(seat.price) and seat.price > 0
        and seat.source_time.utcoffset() is not None and seat.received_time.utcoffset() is not None
        and seat.source_time <= seat.received_time <= observed_at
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
        or len(original.seats) + len(original.excluded_at_limit) != len(final.stocks)
    ):
        return False
    retained = iter(original.seats)
    excluded = iter(original.excluded_at_limit)
    removed = next(excluded, None)
    for stock, choice in zip(final.stocks, final.reply.choices, strict=True):
        if removed is not None and removed.rank == choice.rank:
            if (
                not removed.at_upper_limit or removed.code != stock.code
                or not _valid_price(removed, original.published_at)
                or (original.published_at - removed.source_time).total_seconds() > MAX_CANDIDATE_QUOTE_AGE_SECONDS
            ):
                return False
            removed = next(excluded, None)
            continue
        seat = next(retained, None)
        if (
            seat is None or seat.rank != choice.rank or seat.code != stock.code or seat.name != stock.name
            or seat.board is not stock.board or seat.board is not BoardForCode(seat.code)
            or seat.unverified_st is not stock.unverified_st
            or seat.reason != choice.reason or seat.risk != choice.risk or seat.source != choice.source
            or not _valid_price(seat, original.published_at)
            or (original.published_at - seat.source_time).total_seconds() > MAX_CANDIDATE_QUOTE_AGE_SECONDS
            or seat.evidence_digest != CanonicalDigest((choice, stock))
        ):
            return False
    return True


def VerifyClose(close: SelectionClose, original: SelectionOriginal) -> bool:
    """A close binds the exact ranks from one committed lock, including any gaps."""
    cutoff = datetime.combine(original.published_at.date(), FREEZE_TIME, original.published_at.tzinfo)
    return (
        close.strategy is original.strategy and close.original_digest == original.digest
        and close.frozen_at.utcoffset() is not None and close.observed_at.utcoffset() is not None
        and original.published_at < cutoff <= close.observed_at <= close.frozen_at
        and ShanghaiNow(close.frozen_at).date() == cutoff.date()
        and len(close.seats) == len(original.seats)
        and all(
            item.rank == seat.rank and item.code == seat.code and _valid_price(item, close.observed_at)
            and item.source_time >= cutoff
            and not IsProvisionalCloseTime(item.source_time, item.received_time, close.observed_at)
            for item, seat in zip(close.seats, original.seats, strict=True)
        )
    )


class _Projection:
    def __init__(self) -> None:
        self.read_lock = threading.Lock()
        self.refresh_lock = threading.Lock()
        self.view: SelectionView | None = None
        self._intraday: tuple[SelectionOriginal, ...] = ()

    def read(self, day: date) -> SelectionView:
        with self.read_lock:
            if self.view is not None and self.view.trade_date == day:
                return self.view
            return SelectionView(day, errors=tuple((target, "no_original") for target in _TARGETS))

    def update(self, snapshot: SelectionView) -> SelectionView:
        with self.read_lock:
            if self.view is None or self.view.trade_date <= snapshot.trade_date:
                if not snapshot.after_close:
                    self._intraday = snapshot.originals
                self.view = snapshot
        return snapshot

    def can_close(self, original: SelectionOriginal) -> bool:
        # Loading a lock from disk after 15:00 must never authorize a new GPT close.
        with self.read_lock:
            return original in self._intraday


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
        local = ShanghaiNow(self.now())
        view = self._projection.read(local.date())
        if local.time() < FREEZE_TIME:
            return view
        verified = {close.original_digest for close in view.closes}
        return replace(
            view, after_close=True, originals=tuple(item for item in view.originals if item.digest in verified),
        )

    def restore(self) -> SelectionView:
        with self._projection.refresh_lock:
            self._refresh(ShanghaiNow(self.now()))
            return self.read()

    def _refresh(self, local: datetime, failure: tuple[Strategy, str] | None = None) -> SelectionView:
        day = local.date()
        try:
            snapshot = self.journal.read(day)
        except SelectionUnavailable:
            return self._projection.update(SelectionView(day, after_close=local.time() >= FREEZE_TIME, errors=tuple(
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
        closes = tuple(
            item for item in snapshot.closes if item.frozen_at <= local
            and any(item.original_digest == original.digest for original in valid)
        )
        return self._projection.update(SelectionView(
            day, valid, tuple(errors), closes, snapshot.invalid_closes, local.time() >= FREEZE_TIME,
        ))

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
        limits = {item.code: item for item in market.limit_quotes}
        seats: list[OriginalSeat] = []
        removed: list[SeatQuote] = []
        for choice, stock in zip(final.reply.choices, final.stocks, strict=True):
            limit = limits.get(choice.code)
            if limit is not None and limit.name == stock.name and limit.board is stock.board:
                removed.append(SeatQuote(
                    choice.rank, limit.code, limit.price, limit.source_time, limit.received_time, limit.source, True,
                ))
                continue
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
            scan.market.digest, final.input_digest, final.scan_digest, CanonicalDigest(final), tuple(seats), tuple(removed),
        )
        return original if VerifyOriginal(original, scan, final) else None

    def close(self, strategy: Strategy) -> SelectionView:
        if strategy not in _TARGETS:
            raise ValueError("invalid_selection_target")
        with self._projection.refresh_lock:
            local = ShanghaiNow(self.now())
            if not self.enabled or not self.is_primary() or local.time() < FREEZE_TIME or not self.is_trading_day(local.date()):
                return self._refresh(local)
            previous = self._projection.read(local.date())
            if any(item.strategy is strategy for item in previous.closes):
                return previous
            if previous.after_close and not any(
                item.strategy is strategy and self._projection.can_close(item) for item in previous.originals
            ):
                return previous
            view = self._refresh(local)
            original = next((item for item in view.originals if item.strategy is strategy), None)
            if (
                original is None or not self._projection.can_close(original) or strategy in view.invalid_closes
                or any(item.strategy is strategy for item in view.closes)
            ):
                return view
            close = self._closing_prices(original, local)
            if close is None or not self.is_primary() or ShanghaiNow(self.now()).date() != local.date():
                return view
            try:
                self.journal.save_close(close)
            except SelectionUnavailable:
                return self._projection.update(replace(view, invalid_closes=view.invalid_closes | {strategy}))
            return self._refresh(local)

    def _closing_prices(self, original: SelectionOriginal, local: datetime) -> SelectionClose | None:
        cut = self.selection.capture.read(as_of=local)
        if cut is None or not cut.valid_source or cut.observed_at < datetime.combine(local.date(), FREEZE_TIME, local.tzinfo):
            return None
        rows: list[SeatQuote] = []
        for seat in original.seats:
            matches = [item for item in cut.batch.raw_quotes if item.code == seat.code]
            if len(matches) != 1:
                return None
            quote = matches[0]
            if quote.price is None or quote.name != seat.name or quote.board is not seat.board or quote.is_suspended:
                return None
            rows.append(SeatQuote(
                seat.rank, seat.code, quote.price, quote.source_time, quote.received_time, quote.source, AtUpperLimit(quote),
            ))
        close = SelectionClose(original.strategy, original.digest, local, cut.observed_at, tuple(rows))
        return close if VerifyClose(close, original) else None
