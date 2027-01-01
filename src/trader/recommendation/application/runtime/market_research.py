"""Independent intraday research tasks shared by every scoring profile."""

from __future__ import annotations

import logging
import threading
from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import datetime
from functools import partial

from trader.infra.shutdown import ShutdownDeadline, ShutdownStep
from trader.recommendation.application.pipeline.freeze_publish.event_stream import UnifiedFreezeEventStream
from trader.recommendation.application.pipeline.freeze_publish.snapshot_publisher import UnifiedFreezeIndex
from trader.recommendation.application.runtime.gpt_schedule import GptProgress, GptTask, PlanGptDay
from trader.recommendation.application.runtime.news import NewsRunner
from trader.recommendation.application.runtime.schedule import ShanghaiNow
from trader.recommendation.application.runtime.seat_review import SeatReviewRunner
from trader.recommendation.application.runtime.selection_originals import SelectionOriginals, SelectionUnavailable
from trader.recommendation.domain.evidence.seat_review import CurrentBoards, ReviewSeat
from trader.recommendation.domain.market.quote_freshness import MAX_CANDIDATE_QUOTE_AGE_SECONDS
from trader.recommendation.domain.publication.freeze_identity import ScoredFreeze
from trader.recommendation.domain.publication.models import Strategy
from trader.recommendation.domain.scoring.profile_identity import ScoringProfileId
from trader.recommendation.domain.selection.current import AttachResearchQuotes, ResearchCurrent, ResearchStatus

_LOGGER = logging.getLogger(__name__)
_FINALS = (GptTask.FINAL_TOMORROW, GptTask.FINAL_D25)
_REVIEWS = (GptTask.FIRST_REVIEW, GptTask.SECOND_REVIEW)


def CurrentReviewBoards(
    profiles: tuple[tuple[ScoringProfileId, UnifiedFreezeIndex], ...], now: Callable[[], datetime],
) -> CurrentBoards:
    """The publication lock is held only while copying immutable board references."""
    pairs = UnifiedFreezeIndex.snapshot_batch(tuple(index for _, index in profiles))
    local = ShanghaiNow(now())
    return tuple(
        (profile, snapshot.current)
        for (profile, _), pair in zip(profiles, pairs, strict=True) for snapshot in pair
        if isinstance(snapshot.current, ScoredFreeze) and snapshot.head_gap is None
        and not snapshot.current.is_formal and snapshot.current.preview_context is None
        and snapshot.current.trade_date == local.date() and snapshot.current.observed_at <= local
    )


@dataclass(frozen=True, slots=True)
class ResearchJobs:
    news: NewsRunner
    originals: SelectionOriginals
    reviews: SeatReviewRunner
    current_boards: Callable[[], CurrentBoards]
    events: UnifiedFreezeEventStream
    cancelled: threading.Event
    # Unverified throughput cannot authorize a costly late full-market run.
    scan_seconds: float | None = None
    final_seconds: float | None = None

    def active(self) -> bool:
        return not self.cancelled.is_set() and self.news.enabled and self.news.is_primary()

    def read_status(self) -> ResearchStatus:
        policy = self.news.schedule
        return ResearchStatus(
            self.news.enabled, self.news.is_primary(), self.scan_seconds is not None and self.final_seconds is not None,
            self.news.read(), self.originals.read(), policy.market_scan_time, policy.final_selection_time,
            policy.publish_time, policy.request_cutoff,
        )

    def read_current(self) -> ResearchCurrent:
        selection = self.originals.read()
        now = ShanghaiNow(self.news.now())
        reviews = self.reviews.read(selection.trade_date)
        if reviews:
            seats = {
                ReviewSeat(profile, board.strategy, board.version, item.rank, item.code): item.risk_codes
                for profile, board in self.current_boards() for item in board.items if item.selected
            }
            reviews = tuple(
                item for item in reviews
                if item.status == "pending_verification" and item.seat in seats and item.observed_at <= now
                and (item.source.startswith("https://") or item.source in seats[item.seat])
            )
        cut = self.originals.selection.capture.read()
        if cut is None or not selection.originals or cut.batch.issuer_eligibility.population is None:
            return ResearchCurrent(selection, reviews=reviews)
        batch = cut.batch
        current = AttachResearchQuotes(
            selection, batch.raw_quotes, now=now, observed_at=cut.observed_at,
            unverified_st=cut.batch.issuer_eligibility.population.unverified_st,
            max_age_seconds=MAX_CANDIDATE_QUOTE_AGE_SECONDS, fallback=batch.used_fallback,
        )
        return replace(current, reviews=reviews)

    def restore(self, cancelled: Callable[[], bool]) -> None:
        if cancelled() or self.cancelled.is_set():
            return
        before = self.news.read()
        if self.news.restore() != before:
            self.events.publish_research("hotspots", ShanghaiNow(self.news.now()).date())
        if cancelled() or self.cancelled.is_set():
            return
        previous = self.originals.read()
        if self.originals.restore() != previous:
            self.events.publish_research("current", ShanghaiNow(self.news.now()).date())

    def update_news(self) -> None:
        if not self.active():
            return
        before = self.news.read()
        if self.news.tick() != before:
            self.events.publish_research("hotspots", ShanghaiNow(self.news.now()).date())

    def review(self) -> None:
        local = ShanghaiNow(self.news.now())
        policy = self.news.schedule
        minute = local.hour * 60 + local.minute
        if not self.active() or not policy.first_review_time <= minute < policy.request_cutoff:
            return
        if not self.news.is_trading_day(local.date()):
            return
        view = self.news.read()
        plan = PlanGptDay(
            local, policy, enabled=True, is_primary=True, is_trading_day=True,
            progress=self.reviews.progress(local.date(), view),
        )
        for slot in plan.slots:
            if slot.task in _REVIEWS and self.active() and self.reviews.review(slot, view):
                self.events.publish_research("current", local.date())

    def publish(self) -> None:
        local = ShanghaiNow(self.news.now())
        if not self.active() or local.hour * 60 + local.minute != self.news.schedule.publish_time:
            return
        if not self.news.is_trading_day(local.date()):
            return
        before = self.originals.read()
        for target in (Strategy.TOMORROW, Strategy.D25):
            if self.active():
                self.originals.publish(target)
        if self.originals.read() != before:
            self.events.publish_research("current", local.date())

    def select(self, task: GptTask) -> None:
        local = ShanghaiNow(self.news.now())
        policy = self.news.schedule
        minute = local.hour * 60 + local.minute
        if task == GptTask.MARKET_SCAN:
            due = policy.market_scan_time <= minute < policy.final_selection_time
        else:
            due = task in _FINALS and policy.final_selection_time <= minute < policy.publish_time
        if not due or not self.active() or not self.news.is_trading_day(local.date()):
            return
        journal = self.originals.journal
        day = journal.read(local.date())
        scan = day.scan
        progress = GptProgress(
            local.date(), day.attempted, scan_complete=scan is not None and scan.complete,
            scan_seconds=self.scan_seconds, final_seconds=self.final_seconds,
        )
        plan = PlanGptDay(
            local, self.news.schedule, enabled=True, is_primary=True, is_trading_day=True, progress=progress,
        )
        for slot in plan.slots:
            if slot.task != task or not self.active():
                continue
            if not slot.scheduled_at <= ShanghaiNow(self.news.now()) < slot.deadline_at or not journal.claim(slot):
                continue
            selection = self.originals.selection
            if slot.task == GptTask.MARKET_SCAN:
                journal.finish(slot, selection.scan(slot, self.news.read()))
            elif scan is not None:
                journal.finish(slot, selection.finalize(slot, scan, self.news.read()))
            self.originals.restore()


class MarketResearch:
    """One bounded worker per independent task. No network shares a scoring or freeze worker."""

    def __init__(self, jobs: ResearchJobs) -> None:
        self.jobs = jobs
        self._workers: list[threading.Thread] = []
        self._lock = threading.Lock()

    def start(self) -> bool:
        with self._lock:
            if self._workers or not self.jobs.active():
                return False
            tasks = (
                ("news", self.jobs.update_news), ("review", self.jobs.review), ("publish", self.jobs.publish),
                *((task.value, partial(self.jobs.select, task)) for task in (GptTask.MARKET_SCAN, *_FINALS)),
            )
            for name, task in tasks:
                worker = threading.Thread(
                    target=self._run, args=(task,), name=f"research-{name}", daemon=True,
                )
                worker.start()
                self._workers.append(worker)
            return True

    def _run(self, task: Callable[[], None]) -> None:
        last: datetime | None = None
        while not self.jobs.cancelled.is_set():
            try:
                now = ShanghaiNow(self.jobs.news.now())
                minute = now.replace(second=0, microsecond=0)
                if minute != last:
                    last = minute
                    task()
            except (SelectionUnavailable, OSError, RuntimeError, ValueError) as exc:
                _LOGGER.warning("research task=%s unavailable category=%s", threading.current_thread().name, type(exc).__name__)
            self.jobs.cancelled.wait(1.0)

    def stop(self, *, wait: bool, deadline: ShutdownDeadline | None = None) -> ShutdownStep:
        self.jobs.cancelled.set()
        with self._lock:
            workers = tuple(self._workers)
        if wait:
            shared = deadline or ShutdownDeadline.start(5.0)
            for worker in workers:
                worker.join(shared.remaining_seconds())
        alive = any(worker.is_alive() for worker in workers)
        return ShutdownStep("market_research", not alive, wait and alive)


__all__ = ["CurrentReviewBoards", "MarketResearch", "ResearchJobs"]
