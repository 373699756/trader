"""Run a bounded, shared intraday review without altering any local board."""

from __future__ import annotations

import threading
from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import date, datetime
from typing import Protocol

from trader.recommendation.application.ports.selection_financials import SelectionFinancialsPort
from trader.recommendation.application.ports.selection_risk import ReviewRiskPort
from trader.recommendation.application.runtime.gpt_schedule import GptProgress, GptSlot, GptTask, StopGptBatches
from trader.recommendation.application.runtime.schedule import ShanghaiNow
from trader.recommendation.application.runtime.selection_context import ReadReviewHints, ReadSelectionContext
from trader.recommendation.domain.evidence.hotspots import HotspotView
from trader.recommendation.domain.evidence.seat_review import (
    CaptureReviewSeats,
    CurrentBoards,
    ReviewCapture,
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
        risk: ReviewRiskPort | None = None, financials: SelectionFinancialsPort | None = None,
    ) -> None:
        if not 1 <= batch_size <= 4 or not 1 <= batch_limit <= 12:
            raise ValueError("review_capacity_invalid")
        self._current = current
        self._source = source
        self._now = now
        self._monotonic = monotonic
        self._size = batch_size
        self._limit = batch_limit
        self._risk = risk
        self._financials = financials
        self._day: date | None = None
        self._finished: frozenset[str] = frozenset()
        self._results: tuple[SeatReview, ...] = ()
        self._sync = threading.Lock()
        self._running = threading.Lock()

    def read(self, day: date) -> tuple[SeatReview, ...]:
        with self._sync:
            return self._results if day == self._day else ()

    def progress(self, day: date) -> GptProgress:
        with self._sync:
            if day != self._day:
                return GptProgress(day)
            return GptProgress(day, self._finished, baseline_complete=True)

    def review(self, slot: GptSlot, news: HotspotView) -> bool:
        if slot.task is not GptTask.FIRST_REVIEW or not self._running.acquire(False):
            return False
        try:
            start = ShanghaiNow(self._now())
            if start.date() != slot.scheduled_at.date() or not slot.scheduled_at <= start < slot.deadline_at:
                return False
            with self._sync:
                if self._day == start.date():
                    return False
            deadline = self._monotonic() + (slot.deadline_at - start).total_seconds()
            capture = CaptureReviewSeats(self._current(), news, start)
            subjects = capture.subjects
            if not subjects or len(subjects) > self._size * self._limit:
                return False
            codes = tuple(item.code for item in subjects)
            context = ReadSelectionContext(self._financials, self._risk, codes, start)
            hints = ReadReviewHints(self._risk, codes, start)
            subjects = tuple(
                replace(item, company=context[item.code], hints=hints.get(item.code, ())) for item in subjects
            )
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
                self._day = start.date()
                self._finished = frozenset((slot.task_id,))
                self._results = tuple(results)
            return True
        finally:
            self._running.release()


def _advisories(
    capture: ReviewCapture, batch: ReviewBatch, reply: ReviewReply, observed_at: datetime,
) -> tuple[SeatReview, ...]:
    expected = {item.code: item.sources for item in batch.subjects}
    # A summary can paraphrase another input even when it cites a valid risk code. Isolate the whole call.
    single_sources = {hint.source for item in batch.subjects for hint in item.hints}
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
            reviews.append(SeatReview(
                seat, observed_at, "pending_verification", finding.source, finding.summary,
                single_source=finding.source in single_sources, review_only=bool(single_sources),
            ))
    return tuple(reviews)
