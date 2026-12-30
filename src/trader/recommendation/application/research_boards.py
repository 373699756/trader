"""Immutable snapshots and the read-only view for independent research rankings."""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import date, datetime
from threading import Lock
from typing import Generic, TypeVar

from trader.recommendation.domain.market.models import MarketQuote
from trader.recommendation.domain.publication.models import Strategy
from trader.recommendation.domain.v6_ranking import V6Ranking
from trader.recommendation.domain.v8 import V8Basket


@dataclass(frozen=True, slots=True)
class V8Result:
    trade_date: date
    observed_at: datetime
    generated_at: datetime
    source_hash: str
    previous_date: date | None
    basket: V8Basket


_T = TypeVar("_T", V6Ranking, V8Result)


@dataclass(frozen=True, slots=True)
class BoardView(Generic[_T]):
    status: str
    trade_date: date | None = None
    result: _T | None = None
    failure: str | None = None


@dataclass(frozen=True, slots=True)
class ResearchBoards:
    v6: BoardView[V6Ranking]
    v8: BoardView[V8Result]
    quotes: tuple[MarketQuote, ...] = ()


class BoardQueries:
    """Only use memory on the HTTP path. Never carry a view past a session boundary."""

    def __init__(self, now: Callable[[], datetime], morning_open: int, round_timeout: float) -> None:
        self._now = now
        self._open = morning_open
        self._timeout = round_timeout
        self._lock = Lock()
        self._tomorrow: BoardView[V6Ranking] = BoardView("starting")
        self._d25: BoardView[V6Ranking] = BoardView("starting")
        self._daily: BoardView[V8Result] = BoardView("starting")
        self._v6_day: date | None = None
        self._v8_day: date | None = None

    def update_v6(self, day: date, tomorrow: BoardView[V6Ranking], d25: BoardView[V6Ranking]) -> None:
        with self._lock:
            self._v6_day, self._tomorrow, self._d25 = day, tomorrow, d25

    def update_v8(self, day: date, view: BoardView[V8Result]) -> None:
        with self._lock:
            self._v8_day, self._daily = day, view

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
                if age > self._timeout:
                    return BoardView("stale", day, view.result, "v6_round_expired")
        return view

    def read(
        self, strategy: Strategy, *, cached_quotes: Callable[[Sequence[str]], tuple[MarketQuote, ...]] | None = None,
    ) -> ResearchBoards:
        if strategy not in (Strategy.TOMORROW, Strategy.D25):
            raise ValueError("unsupported_board_strategy")
        now = self._now()
        with self._lock:
            view = self._tomorrow if strategy is Strategy.TOMORROW else self._d25
            v6 = self._visible(self._v6_day, view, now)
            v8 = self._visible(self._v8_day, self._daily, now)
        codes = {seat.code for seat in v6.result.seats} if v6.result else set()
        if v8.result:
            codes.update(position.code for position in v8.result.basket.positions)
        quotes = cached_quotes(sorted(codes)) if cached_quotes and codes else ()
        return ResearchBoards(v6, v8, tuple(q for q in quotes if q.source_time <= now and q.received_time <= now))


__all__ = ["BoardQueries", "BoardView", "ResearchBoards", "V8Result"]
