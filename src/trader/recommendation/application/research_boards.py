"""Immutable snapshots and the read-only view for independent research rankings."""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass, replace
from datetime import date, datetime
from threading import Lock
from typing import Generic, TypeVar

from trader.recommendation.application.ports.static_reference import StaticReferenceRead
from trader.recommendation.domain.market.models import MarketQuote
from trader.recommendation.domain.market.static import StaticIssuer
from trader.recommendation.domain.publication.models import Strategy
from trader.recommendation.domain.v6_ranking import V6Ranking
from trader.recommendation.domain.v8 import V8Basket
from trader.recommendation.domain.v9 import V9Ranking


@dataclass(frozen=True, slots=True)
class V8Anchor:
    code: str
    name: str
    board: str
    source_time: datetime
    pct_change: float


@dataclass(frozen=True, slots=True)
class V8Close:
    capture_digest: str
    signal_at: datetime | None
    anchors: tuple[V8Anchor, ...]
    tomorrow_target: str
    d25_target: str


@dataclass(frozen=True, slots=True)
class V8Result:
    trade_date: date
    observed_at: datetime
    generated_at: datetime
    source_hash: str
    previous_date: date | None
    basket: V8Basket
    close: V8Close | None = None


_T = TypeVar("_T", V6Ranking, V8Result, V9Ranking)
QuoteSnapshot = Callable[[Sequence[str]], tuple[MarketQuote, ...]]


@dataclass(frozen=True, slots=True)
class BoardView(Generic[_T]):
    status: str
    trade_date: date | None = None
    result: _T | None = None
    failure: str | None = None
    missing_days: tuple[tuple[str, int], ...] = ()
    quote_times: tuple[tuple[str, datetime], ...] = ()
    quotes: tuple[MarketQuote, ...] = ()


@dataclass(frozen=True, slots=True)
class ResearchBoards:
    v6: BoardView[V6Ranking]
    v8: BoardView[V8Result]
    issuers: tuple[StaticIssuer, ...] = ()
    v9: BoardView[V9Ranking] = BoardView("starting")


class BoardQueries:
    """Only use memory on the HTTP path. Never carry a view past a session boundary."""

    def __init__(
        self,
        now: Callable[[], datetime],
        morning_open: int,
        round_timeout: float,
        *,
        v8_enabled: bool = True,
    ) -> None:
        self._now = now
        self._open = morning_open
        self._timeout = round_timeout
        self._v8_enabled = v8_enabled
        self._lock = Lock()
        self._tomorrow: BoardView[V6Ranking] = BoardView("starting")
        self._d25: BoardView[V6Ranking] = BoardView("starting")
        self._daily: BoardView[V8Result] = BoardView("starting")
        self._v6_day: date | None = None
        self._v8_day: date | None = None
        self._v9_day: date | None = None
        self._v9_tomorrow: BoardView[V9Ranking] = BoardView("starting")
        self._v9_d25: BoardView[V9Ranking] = BoardView("starting")
        self._quotes: QuoteSnapshot | None = None
        self._reference: Callable[[], StaticReferenceRead] | None = None

    def bind_market(self, quotes: QuoteSnapshot, reference: Callable[[], StaticReferenceRead]) -> None:
        self._quotes = quotes
        self._reference = reference

    def snapshot(self, codes: Sequence[str], as_of: datetime) -> tuple[MarketQuote, ...]:
        if not codes or self._quotes is None:
            return ()
        return tuple(q for q in self._quotes(codes) if q.source_time <= as_of and q.received_time <= as_of)

    def update_v6(self, day: date, tomorrow: BoardView[V6Ranking], d25: BoardView[V6Ranking]) -> None:
        with self._lock:
            self._v6_day, self._tomorrow, self._d25 = day, tomorrow, d25

    def update_v8(self, day: date, view: BoardView[V8Result]) -> None:
        with self._lock:
            self._v8_day, self._daily = day, view

    def update_v9(self, day: date, tomorrow: BoardView[V9Ranking], d25: BoardView[V9Ranking]) -> None:
        with self._lock:
            self._v9_day, self._v9_tomorrow, self._v9_d25 = day, tomorrow, d25

    def _visible(self, day: date | None, view: BoardView[_T], now: datetime) -> BoardView[_T]:
        if day != now.date():
            return BoardView("starting")
        if view.trade_date == day:
            minute = now.hour * 60 + now.minute
            if minute < self._open:
                return BoardView("preopen", day)
            if view.status == "preopen" or (view.status in ("live", "stale") and minute >= 900):
                return BoardView("starting", day)
            if view.status == "closed" and minute < 900:
                return BoardView("starting", day)
            if view.status == "live" and view.result is not None:
                age = (now - view.result.observed_at).total_seconds()
                if age < 0:
                    return BoardView("starting", day)
                if age >= self._timeout:
                    reason = "v8_round_expired" if isinstance(view.result, V8Result) else "v6_round_expired"
                    if isinstance(view.result, V9Ranking):
                        reason = "v9_round_expired"
                    return replace(view, status="stale", failure=reason)
        return view

    @staticmethod
    def _with_quotes(view: BoardView[_T], current: tuple[MarketQuote, ...], now: datetime) -> BoardView[_T]:
        if view.result is None:
            return view
        # A stock can occur on several boards with distinct quotation times.
        if isinstance(view.result, (V6Ranking, V9Ranking)):
            cutoffs = {row.code: row.quote_source_time for row in view.result.seats}
        elif view.result.close is not None:
            cutoffs = {anchor.code: anchor.source_time for anchor in view.result.close.anchors}
        else:
            cutoffs = dict(view.quote_times)
        merged: dict[str, MarketQuote] = {}
        for quote in (*view.quotes, *current):
            if (
                (cutoffs and (quote.code not in cutoffs or quote.source_time < cutoffs[quote.code]))
                or quote.source_time.astimezone(now.tzinfo).date() != view.trade_date
                or quote.received_time > now or quote.source_time > now
                or quote.price is None or quote.price <= 0
            ):
                continue
            previous = merged.get(quote.code)
            if previous is None or quote.source_time > previous.source_time:
                merged[quote.code] = quote
        return replace(view, quotes=tuple(merged.values()))

    def read(self, strategy: Strategy) -> ResearchBoards:
        if strategy not in (Strategy.TOMORROW, Strategy.D25):
            raise ValueError("unsupported_board_strategy")
        now = self._now()
        with self._lock:
            view = self._tomorrow if strategy is Strategy.TOMORROW else self._d25
            v6 = self._visible(self._v6_day, view, now)
            local = self._v9_tomorrow if strategy is Strategy.TOMORROW else self._v9_d25
            v9 = self._visible(self._v9_day, local, now)
            v8: BoardView[V8Result] = (
                self._visible(self._v8_day, self._daily, now) if self._v8_enabled else BoardView("v8_disabled")
            )
        codes = {seat.code for seat in v6.result.seats} if v6.result else set()
        if v8.result:
            codes.update(position.code for position in v8.result.basket.positions)
        if v9.result:
            codes.update(seat.code for seat in v9.result.seats)
        quotes = self.snapshot(sorted(codes), now)
        return ResearchBoards(
            self._with_quotes(v6, quotes, now), self._with_quotes(v8, quotes, now), self.issuers(codes, now),
            self._with_quotes(v9, quotes, now),
        )

    def issuers(self, codes: set[str], now: datetime) -> tuple[StaticIssuer, ...]:
        reference = self._reference().reference if self._reference and codes else None
        if reference and reference.source_time <= now:
            return tuple(item for item in reference.records if item.code in codes)
        return ()


__all__ = ["BoardQueries", "BoardView", "QuoteSnapshot", "ResearchBoards", "V8Anchor", "V8Close", "V8Result"]
