"""Run a bounded, shared intraday review without altering any local board."""

from __future__ import annotations

import threading
from collections.abc import Callable
from dataclasses import dataclass
from datetime import date, datetime
from typing import Protocol

from trader.recommendation.application.runtime.gpt_schedule import GptProgress, GptSlot, GptTask, StopGptBatches
from trader.recommendation.application.runtime.schedule import ShanghaiNow
from trader.recommendation.domain.evidence.hotspots import HotspotView
from trader.recommendation.domain.evidence.seat_review import (
    CaptureReviewSeats,
    CurrentBoards,
    ReviewCapture,
    ReviewChanges,
    ReviewFinding,
    ReviewSubject,
    SeatReview,
)


@dataclass(frozen=True, slots=True)
class ReviewBatch:
    task_id: str
    as_of: datetime
    subjects: tuple[ReviewSubject, ...]


@dataclass(frozen=True, slots=True)
class ReviewReply:
    findings: tuple[ReviewFinding, ...]
    attempts: int
    failure: str = ""


class ReviewSource(Protocol):
    def check(self, batch: ReviewBatch, deadline: float) -> ReviewReply: ...


class SeatReviewRunner:
    def __init__(
        self, current: Callable[[], CurrentBoards], source: ReviewSource, now: Callable[[], datetime],
        monotonic: Callable[[], float], *, batch_size: int, batch_limit: int,
    ) -> None:
        if not 1 <= batch_size <= 4 or not 1 <= batch_limit <= 12:
            raise ValueError("review_capacity_invalid")
        self._current = current
        self._source = source
        self._now = now
        self._monotonic = monotonic
        self._size = batch_size
        self._limit = batch_limit
        self._day: date | None = None
        self._capture: ReviewCapture | None = None
        self._finished: frozenset[str] = frozenset()
        self._results: tuple[SeatReview, ...] = ()
        self._sync = threading.Lock()
        self._running = threading.Lock()

    def read(self, day: date) -> tuple[SeatReview, ...]:
        with self._sync:
            return self._results if day == self._day else ()

    def progress(self, day: date, news: HotspotView) -> GptProgress:
        with self._sync:
            if day != self._day or self._capture is None:
                return GptProgress(day)
            baseline, finished = self._capture, self._finished
        changed = False
        if len(finished) == 1:
            now = ShanghaiNow(self._now())
            if now.date() == day:
                active = CaptureReviewSeats(self._current(), news, now)
                changed = bool(ReviewChanges(active, baseline))
        return GptProgress(day, finished, baseline_complete=True, review_changed=changed)

    def review(self, slot: GptSlot, news: HotspotView) -> bool:
        if slot.task not in (GptTask.FIRST_REVIEW, GptTask.SECOND_REVIEW) or not self._running.acquire(False):
            return False
        try:
            start = ShanghaiNow(self._now())
            if start.date() != slot.scheduled_at.date() or not slot.scheduled_at <= start < slot.deadline_at:
                return False
            with self._sync:
                same_day = self._day == start.date()
                prior = self._capture if same_day else None
                finished = self._finished if same_day else frozenset()
            if (
                slot.task_id in finished or len(finished) >= 2
                or (slot.task == GptTask.FIRST_REVIEW) != (prior is None)
            ):
                return False
            deadline = self._monotonic() + (slot.deadline_at - start).total_seconds()
            capture = CaptureReviewSeats(self._current(), news, start)
            subjects = ReviewChanges(capture, prior)
            if not subjects or len(subjects) > self._size * self._limit:
                return False
            results: list[SeatReview] = []
            halted = ""
            for offset in range(0, len(subjects), self._size):
                if self._monotonic() >= deadline or ShanghaiNow(self._now()) >= slot.deadline_at:
                    return False
                batch = ReviewBatch(f"{slot.task_id}.{offset // self._size}", start, subjects[offset:offset + self._size])
                reply = ReviewReply((), 0, halted) if halted else self._source.check(batch, deadline)
                if StopGptBatches(reply.failure, reply.attempts):
                    halted = reply.failure
                at = ShanghaiNow(self._now())
                if not start <= at < slot.deadline_at or self._monotonic() >= deadline:
                    return False
                results.extend(_advisories(capture, batch, reply, at))
            with self._sync:
                # A partial second round must not wipe out other seats in this same capture.
                by_seat = {item.seat: item for item in self._results} if same_day else {}
                by_seat.update((item.seat, item) for item in results)
                self._day = start.date()
                self._finished = finished | {slot.task_id}
                self._capture = capture
                self._results = tuple(by_seat[seat] for seat in capture.seats if seat in by_seat)
            return True
        finally:
            self._running.release()


def _advisories(
    capture: ReviewCapture, batch: ReviewBatch, reply: ReviewReply, observed_at: datetime,
) -> tuple[SeatReview, ...]:
    expected = {item.code: (*item.risks, *(entry.source_url for entry in item.news)) for item in batch.subjects}
    by_code = {item.code: item for item in reply.findings}
    failure = reply.failure
    if not failure and (set(by_code) != set(expected) or len(by_code) != len(reply.findings)):
        failure = "review_coverage_invalid"
    reviews: list[SeatReview] = []
    for seat in capture.seats:
        if seat.code not in expected:
            continue
        finding = by_code.get(seat.code)
        if failure or finding is None:
            reviews.append(SeatReview(seat, observed_at, "unavailable", failure=failure))
        elif not finding.source and not finding.summary:
            reviews.append(SeatReview(seat, observed_at, "no_finding"))
        elif finding.source not in expected[seat.code] or not finding.summary:
            reviews.append(SeatReview(seat, observed_at, "unavailable", failure="review_source_unverified"))
        else:
            reviews.append(SeatReview(seat, observed_at, "pending_verification", finding.source, finding.summary))
    return tuple(reviews)
