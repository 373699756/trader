"""Shanghai intraday task windows. Planning never sends a request or writes a result."""

from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from enum import Enum

from trader.recommendation.application.runtime.schedule import FREEZE_TIME, ShanghaiNow
from trader.recommendation.domain.market.quote_freshness import QuoteSessionTimes

_STOP_BATCHES = frozenset({
    "authentication", "authorization_required", "account_mismatch", "budget_exhausted", "cancelled",
    "deadline", "duplicate_task", "invalid_receipt", "late_selection", "ledger_unavailable", "manual_limit",
    "model_mismatch", "outside_window", "period_unverified", "quota", "rate_limit", "reconciliation_required",
    "request_limit", "request_rejected", "reservation_exceeded", "reservation_mismatch", "temporary_limit",
    "usage_exceeded",
})


def StopGptBatches(error: str, attempts: int) -> bool:
    """A rejected admission or a shared account failure stops later requests in this run."""
    return bool(error) and (attempts == 0 or error in _STOP_BATCHES)


@dataclass(frozen=True, slots=True)
class GptDayPolicy:
    sessions: QuoteSessionTimes
    prepare_time: int
    news_times: tuple[int, ...]
    market_scan_time: int
    first_review_time: int
    final_selection_time: int
    publish_time: int
    request_cutoff: int
    hotspot_stock_limit: int


class GptTask(str, Enum):
    NEWS = "news"
    MARKET_SCAN = "market_scan"
    FIRST_REVIEW = "first_review"
    FINAL_TOMORROW = "final_tomorrow"
    FINAL_D25 = "final_d25"
    RERANK_TOMORROW = "rerank_tomorrow"
    RERANK_D25 = "rerank_d25"


@dataclass(frozen=True, slots=True)
class GptSlot:
    task: GptTask
    scheduled_at: datetime
    deadline_at: datetime

    def can_start(self, now: datetime) -> bool:
        """Only in-flight news requests may use the second minute of the slot."""
        if not self.scheduled_at <= now < self.deadline_at:
            return False
        return self.task != GptTask.NEWS or now < self.scheduled_at + timedelta(minutes=1)

    @property
    def task_id(self) -> str:
        return f"{self.scheduled_at:%Y%m%d}.{self.task.value}.{self.scheduled_at:%H%M}"


@dataclass(frozen=True, slots=True)
class GptProgress:
    """Only verified coverage enables a final, even on restart."""

    trade_date: date
    finished: frozenset[str] = frozenset()
    scan_complete: bool = False
    baseline_complete: bool = False
    scan_seconds: float | None = None
    final_seconds: float | None = None


@dataclass(frozen=True, slots=True)
class GptPlan:
    prepare_at: datetime | None
    publish_at: datetime
    cutoff_at: datetime
    slots: tuple[GptSlot, ...]
    state: str


def _fits(seconds: float | None, remaining: float) -> bool:
    return seconds is not None and math.isfinite(seconds) and 0 < seconds < remaining


def PlanGptDay(
    now: datetime, schedule: GptDayPolicy, *, is_trading_day: bool, enabled: bool,
    is_primary: bool, progress: GptProgress | None = None,
) -> GptPlan:
    local = ShanghaiNow(now)
    if progress is None or progress.trade_date != local.date():
        progress = GptProgress(local.date())

    def at(minute: int) -> datetime:
        return local.replace(hour=minute // 60, minute=minute % 60, second=0, microsecond=0)

    sessions = schedule.sessions
    prepare = at(schedule.prepare_time) if is_trading_day else None
    publish, cutoff = at(schedule.publish_time), at(schedule.request_cutoff)
    due: list[GptSlot] = []

    def plan(state: str) -> GptPlan:
        return GptPlan(prepare, publish, cutoff, tuple(due), state)

    if not is_trading_day:
        return plan("non_trading_day")
    if not enabled:
        return plan("disabled")
    if not is_primary:
        return plan("preview")
    if local.time() >= FREEZE_TIME:
        return plan("after_close")
    if local >= cutoff or local >= at(sessions.afternoon_close):
        return plan("cutoff")
    if local < at(sessions.morning_open):
        return plan("before_open")
    lunch = at(sessions.morning_close)
    if lunch <= local < at(sessions.afternoon_open):
        return plan("lunch")

    def offer(task: GptTask, start: int, end: datetime) -> None:
        slot = GptSlot(task, at(start), end)
        if slot.can_start(local) and slot.task_id not in progress.finished:
            due.append(slot)

    for minute in schedule.news_times:
        offer(GptTask.NEWS, minute, at(minute + 2))
    final = at(schedule.final_selection_time)
    if not progress.scan_complete:
        if _fits(progress.scan_seconds, (final - local).total_seconds()) and _fits(
            progress.final_seconds, (publish - final).total_seconds()
        ):
            offer(GptTask.MARKET_SCAN, schedule.market_scan_time, final)
    elif _fits(progress.final_seconds, (publish - local).total_seconds()):
        for task in (GptTask.FINAL_TOMORROW, GptTask.FINAL_D25):
            offer(task, schedule.final_selection_time, publish)
    if not progress.baseline_complete:
        offer(GptTask.FIRST_REVIEW, schedule.first_review_time, publish)
    for task in (GptTask.RERANK_TOMORROW, GptTask.RERANK_D25):
        offer(task, schedule.publish_time, at(schedule.publish_time + 1))
    return plan("read_originals" if local >= publish else "intraday")


__all__ = ["GptDayPolicy", "GptPlan", "GptProgress", "GptSlot", "GptTask", "PlanGptDay", "StopGptBatches"]
