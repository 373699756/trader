"""Coordinate one shared, independently recoverable daily news lane."""

from __future__ import annotations

import hashlib
import threading
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import date, datetime
from typing import Protocol

from trader.recommendation.application.runtime.gpt_schedule import (
    GptDayPolicy,
    GptProgress,
    GptSlot,
    GptTask,
    PlanGptDay,
)
from trader.recommendation.application.runtime.schedule import ShanghaiNow
from trader.recommendation.domain.evidence.hotspots import (
    HotspotBriefing,
    HotspotSnapshot,
    HotspotView,
    NewsContext,
    VerifyHotspots,
)


class NewsUnavailable(Exception):
    """The dedicated news lane cannot obtain or persist a result."""


@dataclass(frozen=True, slots=True)
class NewsReply:
    briefing: HotspotBriefing | None
    retrieved_urls: tuple[str, ...]
    error: str


@dataclass(frozen=True, slots=True)
class NewsDay:
    attempted: frozenset[str]
    view: HotspotView


class NewsJournal(Protocol):
    def read(self, day: date) -> NewsDay: ...

    def claim(self, slot: GptSlot, event_limit: int) -> bool: ...

    def finish(self, slot: GptSlot, snapshot: HotspotSnapshot | None, failure: str) -> None: ...


class NewsSource(Protocol):
    def retrieve(self, slot: GptSlot, *, as_of: datetime, deadline: float, event_topic: str) -> NewsReply: ...


_EMPTY = HotspotView("unavailable", None, "no_news_today")


class _NewsProjection:
    """The read path never opens the journal, waits for HTTP or crosses a business date."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._refresh_lock = threading.Lock()
        self._day: date | None = None
        self._latest = _EMPTY

    def read(self, day: date) -> HotspotView:
        with self._lock:
            return self._latest if day == self._day else _EMPTY

    def refresh(self, journal: NewsJournal, day: date) -> NewsDay | None:
        # Serialize the read and publication together, but never hold the
        # projection's reader lock during a journal operation or HTTP request.
        with self._refresh_lock:
            try:
                current = journal.read(day)
            except NewsUnavailable:
                self._publish(day, HotspotView("unavailable", None, "journal_unavailable"))
                return None
            self._publish(day, current.view)
            return current

    def mark_unavailable(self, day: date) -> None:
        with self._refresh_lock:
            self._publish(day, HotspotView("unavailable", None, "journal_unavailable"))

    def _publish(self, day: date, view: HotspotView) -> None:
        with self._lock:
            if self._day is not None and day < self._day:
                return
            previous = self._latest.snapshot if day == self._day else None
            if previous is not None and view.snapshot is None:
                view = HotspotView("stale", previous, view.reason)
            self._day, self._latest = day, view


@dataclass(frozen=True, slots=True)
class NewsRunner:
    schedule: GptDayPolicy
    journal: NewsJournal
    source: NewsSource
    context: Callable[[], NewsContext] | None
    now: Callable[[], datetime]
    monotonic: Callable[[], float]
    is_trading_day: Callable[[date], bool]
    is_primary: Callable[[], bool]
    enabled: bool
    _projection: _NewsProjection = field(default_factory=_NewsProjection, repr=False)

    def read(self) -> HotspotView:
        view = self._projection.read(ShanghaiNow(self.now()).date())
        if view == _EMPTY and self.context is None:
            return HotspotView("unavailable", None, "news_context_unavailable")
        return view

    def restore(self) -> HotspotView:
        """Refresh from the journal on startup or a background tick only."""
        self._projection.refresh(self.journal, ShanghaiNow(self.now()).date())
        return self.read()

    def tick(self, *, event_id: str = "") -> HotspotView:
        """One invocation dispatches at most one slot. Re-evaluate before every send."""
        now = ShanghaiNow(self.now())
        if self.context is None or not self.enabled or not self.is_primary() or not self.is_trading_day(now.date()):
            return self.read()
        try:
            previous = self._projection.refresh(self.journal, now.date())
            if previous is None:
                return self.read()
            digest = hashlib.sha256(event_id.encode()).hexdigest() if event_id else ""
            plan = PlanGptDay(
                now, self.schedule, enabled=self.enabled, is_primary=True, is_trading_day=True,
                progress=GptProgress(now.date(), previous.attempted), event_digest=digest,
            )
            task = GptTask.EVENT if event_id else GptTask.NEWS
            slot = next((item for item in plan.slots if item.task == task), None)
            if slot is None:
                return self.read()
            topic = ""
            if event_id:
                try:
                    topic = next((
                        item.topic for item in self.context().evidence
                        if item.event_id == event_id and item.major is True and item.is_original is True
                        and item.verified_at <= now and ShanghaiNow(item.published_at).date() == now.date()
                    ), "")
                except (NewsUnavailable, OSError, ValueError):
                    return self.read()
                if not topic:
                    return self.read()
            if not self.journal.claim(slot, self.schedule.event_search_limit):
                return self.restore()
            snapshot, reason = self._obtain(slot, topic)
            self.journal.finish(slot, snapshot, reason)
        except NewsUnavailable:
            self._projection.mark_unavailable(now.date())
            return self.read()
        return self.restore()

    def _obtain(self, slot: GptSlot, topic: str) -> tuple[HotspotSnapshot | None, str]:
        started = ShanghaiNow(self.now())
        if self.context is None or not self.is_primary() or not slot.scheduled_at <= started < slot.deadline_at:
            return None, "window_closed"
        deadline = self.monotonic() + (slot.deadline_at - started).total_seconds()
        try:
            reply = self.source.retrieve(slot, as_of=started, deadline=deadline, event_topic=topic)
            if reply.briefing is None:
                return None, reply.error or "no_briefing"
            context = self.context()
            observed = ShanghaiNow(self.now())
            if not started <= observed < slot.deadline_at or self.monotonic() >= deadline:
                return None, "late_response"
            snapshot = VerifyHotspots(
                reply.briefing, context, retrieved_urls=reply.retrieved_urls, now=observed,
                stock_limit=self.schedule.hotspot_stock_limit,
            )
        except (NewsUnavailable, OSError, ValueError):
            return None, "news_unavailable"
        return (snapshot, "") if snapshot is not None else (None, "unverified_evidence")


__all__ = ["NewsDay", "NewsJournal", "NewsReply", "NewsRunner", "NewsSource", "NewsUnavailable"]
