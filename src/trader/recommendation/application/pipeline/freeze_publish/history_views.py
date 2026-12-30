"""Bounded read delivery of committed dates, frozen boards and verified settlements."""

from __future__ import annotations

import threading
import time
from collections import OrderedDict, deque
from collections.abc import Callable
from concurrent.futures import CancelledError, Future
from concurrent.futures import TimeoutError as FutureTimeout
from dataclasses import dataclass
from datetime import date
from functools import partial
from typing import Generic, TypeVar

from trader.infra.shutdown import ShutdownDeadline, ShutdownStep
from trader.recommendation.application.pipeline.freeze_publish.read_only_queries import (
    FreezeHistoryReaderPort,
    HistoryPendingError,
    OutcomeSummaryReaderPort,
    OutcomeTierSummary,
    TargetOutcomeView,
)
from trader.recommendation.application.ports.freeze_records import FreezeRecordUnavailableError
from trader.recommendation.domain.publication.historical_freeze import HistoricalFreezeRecord
from trader.recommendation.domain.publication.models import Strategy

_Key = TypeVar("_Key")
_Value = TypeVar("_Value")


@dataclass
class _Entry(Generic[_Value]):
    result: Future[_Value]
    expires: float = float("inf")


class _Snapshots(Generic[_Key, _Value]):
    """Entries and the work queue share the same lock. No lock is held over I/O."""

    def __init__(self, capacity: int) -> None:
        self.capacity = capacity
        self.entries: OrderedDict[_Key, _Entry[_Value]] = OrderedDict()

    def clear(self) -> None:
        for entry in self.entries.values():
            entry.result.cancel()
        self.entries.clear()


class HistoryReadViews:
    """One profile's read-only history lane. Never run a failed submission inline."""

    def __init__(
        self,
        records: FreezeHistoryReaderPort,
        outcomes: OutcomeSummaryReaderPort,
        *,
        monotonic: Callable[[], float] = time.monotonic,
    ) -> None:
        self._records = records
        self._outcomes = outcomes
        self._monotonic = monotonic
        self._changed = threading.Condition()
        self._pending: deque[Callable[[], None]] = deque()
        self._thread: threading.Thread | None = None
        self._closed = False
        self._dates = _Snapshots[tuple[Strategy, int, int | None, int | None], tuple[date, ...]](16)
        self._boards = _Snapshots[tuple[Strategy, date], HistoricalFreezeRecord | None](2)
        self._summaries = _Snapshots[tuple[Strategy, int], tuple[OutcomeTierSummary, ...]](2)
        self._targets = _Snapshots[tuple[str, str], tuple[TargetOutcomeView, ...]](8)
        self._on_board: Callable[[HistoricalFreezeRecord], None] | None = None

    def bind_board_observer(self, observer: Callable[[HistoricalFreezeRecord], None]) -> None:
        self._on_board = observer

    def start(self) -> bool:
        with self._changed:
            if self._closed or self._thread is not None:
                return False
            worker = threading.Thread(target=self._run, name="trader-history-views", daemon=True)
            worker.start()
            self._thread = worker
            return True

    def stop(self, *, wait: bool = True, deadline: ShutdownDeadline | None = None) -> ShutdownStep:
        with self._changed:
            self._closed = True
            self._pending.clear()
            self._dates.clear()
            self._boards.clear()
            self._summaries.clear()
            self._targets.clear()
            self._changed.notify_all()
            worker = self._thread
        if wait and worker is not None:
            worker.join((deadline or ShutdownDeadline.start(1.0)).remaining_seconds())
        alive = worker is not None and worker.is_alive()
        return ShutdownStep("history_views", not alive, alive)

    def _run(self) -> None:
        while True:
            with self._changed:
                self._changed.wait_for(lambda: self._closed or bool(self._pending))
                if self._closed:
                    return
                read = self._pending.popleft()
            read()

    def _read(
        self,
        snapshots: _Snapshots[_Key, _Value],
        key: _Key,
        load: Callable[[], _Value],
        *, positive_ttl: float = 1.0,
    ) -> _Value:
        entries = snapshots.entries
        with self._changed:
            if self._closed or self._thread is None or not self._thread.is_alive():
                raise HistoryPendingError("history_views_not_running")
            entry = entries.get(key)
            if entry is not None and entry.expires > self._monotonic():
                entries.move_to_end(key)
                result = entry.result
            else:
                if len(self._pending) >= 16:
                    raise HistoryPendingError("history_views_busy")
                if entry is None and len(entries) >= snapshots.capacity:
                    oldest = next((item for item, value in entries.items() if value.result.done()), None)
                    if oldest is None:
                        raise HistoryPendingError("history_views_busy")
                    del entries[oldest]
                result = Future()
                entry = _Entry(result)
                entries[key] = entry
                self._pending.append(partial(self._prepare, load, entry))
                self._changed.notify()
        try:
            value = result.result(timeout=0.05)
        except (CancelledError, FutureTimeout) as exc:
            raise HistoryPendingError("history_views_pending") from exc
        except FreezeRecordUnavailableError:
            with self._changed:
                entry = entries.get(key)
                if entry is not None and entry.result is result:
                    del entries[key]
            raise
        # Start the brief reuse window on delivery. A cold read can finish
        # after the HTTP deadline and the next calendar poll is 30 seconds away.
        with self._changed:
            entry = entries.get(key)
            if entry is not None and entry.result is result:
                reuse = positive_ttl if value is not None else 1.0
                entry.expires = min(entry.expires, self._monotonic() + reuse)
        return value

    def _prepare(
        self,
        load: Callable[[], _Value],
        entry: _Entry[_Value],
    ) -> None:
        result = entry.result
        if result.cancelled():
            return
        try:
            value = _load_view(load)
        except FreezeRecordUnavailableError as exc:
            with self._changed:
                if not result.cancelled():
                    entry.expires = self._monotonic() + 60.0
                    result.set_exception(exc)
            return
        with self._changed:
            if not self._closed:
                entry.expires = self._monotonic() + 60.0
                result.set_result(value)

    def list_dates(
        self,
        strategy: Strategy,
        *,
        limit: int = 31,
        year: int | None = None,
        month: int | None = None,
    ) -> tuple[date, ...]:
        return self._read(
            self._dates,
            (strategy, limit, year, month),
            partial(self._records.list_dates, strategy, limit=limit, year=year, month=month),
        )

    def load_history(self, strategy: Strategy, trade_date: date) -> HistoricalFreezeRecord | None:
        def load() -> HistoricalFreezeRecord | None:
            record = self._records.load_history(strategy, trade_date)
            if record is not None and self._on_board is not None:
                self._on_board(record)
            return record

        # The frozen selection is immutable. Quotes and settlement are still read separately.
        return self._read(self._boards, (strategy, trade_date), load, positive_ttl=30.0)

    def summaries(self, strategy: Strategy, *, limit: int = 31) -> tuple[OutcomeTierSummary, ...]:
        return self._read(self._summaries, (strategy, limit), partial(self._outcomes.summaries, strategy, limit=limit))

    def target_outcomes(self, record: HistoricalFreezeRecord) -> tuple[TargetOutcomeView, ...]:
        return self._read(
            self._targets,
            (record.version, record.payload_hash),
            partial(self._outcomes.target_outcomes, record),
        )


def _load_view(load: Callable[[], _Value]) -> _Value:
    try:
        return load()
    except (OSError, RuntimeError, ValueError, ArithmeticError, TypeError, LookupError) as exc:
        raise FreezeRecordUnavailableError("history_view_unavailable") from exc


__all__ = ["HistoryReadViews"]
