"""Independent intraday research tasks shared by every scoring profile."""

from __future__ import annotations

import logging
import math
import threading
from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import datetime
from functools import partial

from trader.infra.shutdown import ShutdownDeadline, ShutdownStep
from trader.recommendation.application.pipeline.freeze_publish.event_stream import UnifiedFreezeEventStream
from trader.recommendation.application.pipeline.freeze_publish.profile_ranking import ProfileRankings
from trader.recommendation.application.pipeline.freeze_publish.snapshot_publisher import UnifiedFreezeIndex
from trader.recommendation.application.runtime.gpt_schedule import GptProgress, GptTask, PlanGptDay
from trader.recommendation.application.runtime.news import NewsRunner
from trader.recommendation.application.runtime.schedule import FREEZE_TIME, ShanghaiNow
from trader.recommendation.application.runtime.seat_review import SeatReviewRunner
from trader.recommendation.application.runtime.selection_originals import SelectionOriginals, SelectionUnavailable
from trader.recommendation.domain.evidence.seat_review import CurrentBoards, ReviewSeat
from trader.recommendation.domain.market.quote_freshness import MAX_CANDIDATE_QUOTE_AGE_SECONDS
from trader.recommendation.domain.publication.freeze_identity import ScoredFreeze
from trader.recommendation.domain.publication.models import Strategy
from trader.recommendation.domain.scoring.profile_identity import ScoringProfileId
from trader.recommendation.domain.selection.company_risk import IsCompanySource
from trader.recommendation.domain.selection.current import AttachResearchQuotes, ResearchCurrent, ResearchStatus

_LOGGER = logging.getLogger(__name__)
_FINALS = (GptTask.FINAL_TOMORROW, GptTask.FINAL_D25)
_RERANK = (GptTask.RERANK_TOMORROW, GptTask.RERANK_D25)


@dataclass(frozen=True, slots=True)
class SelectionTiming:
    """Use historical durations for scheduling, with the full HTTP timeout as a floor."""

    scan_batch_seconds: float
    tomorrow_seconds: float
    d25_seconds: float
    timeout_seconds: float
    batch_size: int = 100
    final_size: int = 92

    def __post_init__(self) -> None:
        durations = (self.scan_batch_seconds, self.tomorrow_seconds, self.d25_seconds, self.timeout_seconds)
        if (
            any(type(value) not in (float, int) or not math.isfinite(value) or value <= 0 for value in durations)
            or type(self.batch_size) is not int or not 1 <= self.batch_size <= 100
            or type(self.final_size) is not int or self.final_size < 1
        ):
            raise ValueError("invalid_selection_timing")

    def _estimate(self, seconds: float, requests: int) -> float:
        # Allow 50% variation or the full HTTP timeout per sequential call, plus one spare timeout.
        return requests * max(seconds * 1.5, self.timeout_seconds) + self.timeout_seconds

    def scan_seconds(self, eligible: int, batch_size: int) -> float | None:
        if eligible <= 0 or not 1 <= batch_size <= self.batch_size:
            return None
        batches = (eligible + batch_size - 1) // batch_size
        # Each batch may nominate two per strategy. Extra news entrants are checked before each final.
        if batches > 45 or min(eligible, batches * 2) > self.final_size:
            return None
        return self._estimate(self.scan_batch_seconds, batches)

    def final_seconds(self) -> float:
        return self._estimate(max(self.tomorrow_seconds, self.d25_seconds), 1)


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
    timing: SelectionTiming | None = None
    rankings: ProfileRankings | None = None
    indexes: tuple[tuple[ScoringProfileId, UnifiedFreezeIndex], ...] = ()
    company_notice: Callable[[tuple[str, ...], datetime], None] | None = None
    company_refresh: Callable[[], None] | None = None

    def _notify_company(self, codes: set[str]) -> None:
        """Only enqueue on the review workers. No publication, I/O or model call on the read path."""
        if not codes or self.company_notice is None or not self.active():
            return
        try:
            self.company_notice(tuple(sorted(codes)), ShanghaiNow(self.news.now()))
        except (OSError, ValueError, RuntimeError) as exc:
            _LOGGER.warning("Company recheck notification unavailable: %s", type(exc).__name__)

    def active(self) -> bool:
        return not self.cancelled.is_set() and self.news.enabled and self.news.is_primary()

    def refresh_due(self, now: datetime) -> bool:
        sessions = self.news.schedule.sessions
        minute = now.hour * 60 + now.minute
        return (
            sessions.morning_open <= minute < sessions.morning_close
            or sessions.afternoon_open <= minute < sessions.afternoon_close
        ) and self.active() and self.news.is_trading_day(now.date())

    def read_status(self) -> ResearchStatus:
        policy = self.news.schedule
        selection = self.originals.read()
        covered = {entry.strategy for entry in selection.originals if entry.covered == entry.eligible > 0}
        return ResearchStatus(
            self.news.enabled, self.news.is_primary(), covered == {Strategy.TOMORROW, Strategy.D25},
            self.news.read(), selection, policy.market_scan_time, policy.final_selection_time,
            policy.publish_time, policy.request_cutoff,
        )

    def read_current(self) -> ResearchCurrent:
        selection = self.originals.read()
        if selection.after_close:
            return ResearchCurrent(selection)
        now = ShanghaiNow(self.news.now())
        reviews = self.reviews.read(selection.trade_date)
        if self.rankings:
            reviews = self.rankings.hints(self.current_boards(), reviews)
        if reviews:
            seats = {
                ReviewSeat(profile, board.strategy, board.version, item.rank, item.code): item.risk_codes
                for profile, board in self.current_boards() for item in board.items if item.selected
            }
            reviews = tuple(
                item for item in reviews
                if item.status == "pending_verification" and item.seat in seats and item.observed_at <= now
                and (item.source.startswith("https://") or IsCompanySource(item.source) or item.source in seats[item.seat])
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

    def restore(self) -> None:
        """Restore before the first scoring cycle. After the close, local recovery owns missing seats."""
        if self.cancelled.is_set():
            return
        local = ShanghaiNow(self.news.now())
        if self.rankings and local.time() < FREEZE_TIME:
            try:
                self.rankings.restore(local.date())
            except OSError:
                _LOGGER.warning("profile ranking receipts unavailable day=%s", local.date())
        previous = self.originals.read()
        self.originals.restore()
        if self.originals.read() != previous:
            self.events.publish_research("current", local.date())
        if self.cancelled.is_set():
            return
        before = self.news.read()
        if self.news.restore() != before:
            self.events.publish_research("hotspots", ShanghaiNow(self.news.now()).date())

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
        if not self.active() or not policy.first_review_time <= minute < policy.publish_time:
            return
        if not self.news.is_trading_day(local.date()):
            return
        view = self.news.read()
        plan = PlanGptDay(
            local, policy, enabled=True, is_primary=True, is_trading_day=True,
            progress=self.reviews.progress(local.date()),
        )
        for slot in plan.slots:
            if slot.task is GptTask.FIRST_REVIEW and self.active() and self.reviews.review(slot, view):
                self._notify_company({
                    item.seat.code for item in self.reviews.read(local.date()) if item.status == "pending_verification"
                })
                self.events.publish_research("current", local.date())

    def rerank(self, task: GptTask) -> None:
        now = ShanghaiNow(self.news.now())
        schedule = self.news.schedule
        if (
            self.rankings is None or not self.active() or now.hour * 60 + now.minute != schedule.publish_time
            or not self.news.is_trading_day(now.date())
        ):
            return
        plan = PlanGptDay(now, schedule, enabled=True, is_primary=True, is_trading_day=True)
        for slot in plan.slots:
            if slot.task != task:
                continue
            locks = self.rankings.rank(
                slot, self.originals.selection, self.current_boards, self.news.read(), self.reviews.read(now.date()),
            )
            if locks:
                self.rankings.publish(locks, dict(self.indexes), self.originals.selection, self.events)
                self._notify_company({
                    item.code for lock in locks for item in lock.decision.findings if item.source and item.summary
                })
                self.events.publish_research("current", now.date())

    def publish(self) -> None:
        local = ShanghaiNow(self.news.now())
        closing = local.time() >= FREEZE_TIME
        if not self.active() or not closing and (
            self.timing is None or local.hour * 60 + local.minute != self.news.schedule.publish_time
        ):
            return
        if not self.news.is_trading_day(local.date()):
            return
        before = self.originals.read()
        for target in (Strategy.TOMORROW, Strategy.D25):
            if self.active():
                if closing:
                    self.originals.close(target)
                else:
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
        timing = self.timing
        if timing is None or not due or not self.active() or not self.news.is_trading_day(local.date()):
            return
        journal = self.originals.journal
        day = journal.read(local.date())
        scan = day.scan
        selection = self.originals.selection
        # Check the minimum window and durable task ID before projecting the full universe.
        count = len(scan.market.eligible) if scan is not None and scan.market is not None else 1
        estimate = timing.scan_seconds(count, selection.market_batch_size)
        if estimate is None:
            return
        progress = GptProgress(
            local.date(), day.attempted, scan_complete=scan is not None and scan.complete,
            scan_seconds=estimate, final_seconds=timing.final_seconds(),
        )
        plan = PlanGptDay(
            local, policy, enabled=True, is_primary=True, is_trading_day=True, progress=progress,
        )
        for slot in plan.slots:
            if slot.task != task or not self.active():
                continue
            view = self.news.read()
            market = None
            required = timing.final_seconds()
            if slot.task == GptTask.MARKET_SCAN:
                market = selection.project(local, view)
                if market is None or not market.complete:
                    return
                duration = timing.scan_seconds(len(market.eligible), selection.market_batch_size)
                if duration is None:
                    return
                required = duration
            now = ShanghaiNow(self.news.now())
            if now < slot.scheduled_at or (slot.deadline_at - now).total_seconds() <= required:
                return
            if not self.active() or not journal.claim(slot):
                return
            if slot.task == GptTask.MARKET_SCAN:
                journal.finish(slot, selection.scan_projected(slot, market))
            elif scan is not None:
                journal.finish(slot, selection.finalize(slot, scan, view, max_candidates=timing.final_size))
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
            tasks: list[tuple[str, Callable[[], None]]] = [("review", self.jobs.review)]
            if self.jobs.news.context is not None:
                tasks.append(("news", self.jobs.update_news))
            tasks.append(("publish", self.jobs.publish))
            if self.jobs.company_refresh is not None:
                tasks.append(("company-refresh", self.jobs.company_refresh))
            if self.jobs.rankings is not None:
                for ranking_task in _RERANK:
                    tasks.append((ranking_task.value, partial(self.jobs.rerank, ranking_task)))
            if self.jobs.timing is not None:
                for selection_task in (GptTask.MARKET_SCAN, *_FINALS):
                    tasks.append((selection_task.value, partial(self.jobs.select, selection_task)))
            for name, task in tasks:
                worker = threading.Thread(
                    target=self._run, args=(task, name in {item.value for item in _RERANK}),
                    name=f"research-{name}", daemon=True,
                )
                worker.start()
                self._workers.append(worker)
            return True

    def _run(self, task: Callable[[], None], ranking: bool = False) -> None:
        last: datetime | None = None
        while not self.jobs.cancelled.is_set():
            try:
                now = ShanghaiNow(self.jobs.news.now())
                minute = now.replace(second=0, microsecond=0)
                ranking_due = ranking and now.hour * 60 + now.minute == self.jobs.news.schedule.publish_time
                if task is self.jobs.company_refresh:
                    if self.jobs.refresh_due(now):
                        task()
                elif minute != last or ranking_due or (task == self.jobs.publish and (now.hour, now.minute) == (15, 0)):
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


__all__ = ["CurrentReviewBoards", "MarketResearch", "ResearchJobs", "SelectionTiming"]
