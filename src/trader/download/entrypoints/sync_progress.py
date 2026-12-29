"""One command clock and independent task lifetimes for download feedback."""

from __future__ import annotations

import math
import sys
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, replace
from threading import Lock
from typing import TypeVar

from trader.download.application.progress_events import DownloadProgressEvent
from trader.download.application.progress_message import (
    ProgressField,
    ProgressLevel,
    ProgressMessage,
    ProgressTask,
)
from trader.download.domain.download_failure import DownloadFailureContext
from trader.download.infra.history_sync_failure import HistoryFailureDetail
from trader.download.infra.progress_projection import ProjectDownloadProgress, WithProgressTime
from trader.infra.progress_format import ProgressDuration
from trader.infra.progress_heartbeat import ProgressHeartbeat
from trader.infra.shutdown import ShutdownStep
from trader.infra.signal_cancellation import ManualCancellationScope

_Result = TypeVar("_Result")


@dataclass
class _TaskTiming:
    started: float
    updated: float
    emitted: float
    latest: ProgressMessage
    ended: bool = False


class SyncProgress:
    """Project typed task events; heartbeats only repeat observed facts."""

    def __init__(
        self,
        report: Callable[[ProgressMessage], None],
        monotonic: Callable[[], float],
        *,
        started_at: float | None = None,
    ) -> None:
        now = monotonic()
        if started_at is not None and (not math.isfinite(started_at) or not 0 <= started_at <= now):
            raise ValueError("sync_progress_start_invalid")
        self._started = now if started_at is None else started_at
        self._monotonic = monotonic
        self._report = report
        self._tasks: dict[ProgressTask, _TaskTiming] = {}
        self._observers: dict[tuple[str, str | None], Callable[[], ProgressMessage | None]] = {}
        self._lock = Lock()

    def __call__(self, event: DownloadProgressEvent) -> None:
        message = ProjectDownloadProgress(event)
        with self._lock:
            self._accept(message)

    def _accept(self, message: ProgressMessage) -> None:
        task = message.task
        if task is None:
            raise ValueError("sync_progress_task_missing")
        if message.owner_finished:
            self._finish_owner(task.owner)
        now = self._monotonic()
        timing = self._tasks.get(task)
        if timing is None:
            timing = _TaskTiming(now, now, float("-inf"), message)
            self._tasks[task] = timing
        elif message.state == "开始":
            timing.ended = False
        immediate = message.immediate or message.state in {"开始", "完成", "失败", "重试", "取消"} or message.finished or message.stock_failure_code is not None
        changed = message.fields != timing.latest.fields or message.rows != timing.latest.rows
        timing.latest = message
        if changed:
            timing.updated = now
        timing.ended = timing.ended or message.finished or message.owner_finished
        interval = message.heartbeat_interval_seconds if message.state == "等待" or message.throttle_to_heartbeat else 1.0
        if immediate or now - timing.emitted >= interval:
            self._emit(task, timing, message, now)

    def _emit(self, task: ProgressTask, timing: _TaskTiming, message: ProgressMessage, now: float) -> None:
        measured = message.stage_elapsed_seconds
        if measured is None:
            measured = now - timing.started
        self._report(WithProgressTime(message, now - self._started, None if measured == "not_run" else measured))
        timing.emitted = now

    def heartbeat(self) -> None:
        """Expose each unfinished phase independently, even when other phases print."""
        with self._lock:
            observers = tuple(self._observers.items())
        for identity, observer in observers:
            message = observer()
            if message is not None:
                with self._lock:
                    if self._observers.get(identity) is observer:
                        self._accept(message)
        with self._lock:
            now = self._monotonic()
            for task, timing in self._tasks.items():
                observed = (task.owner, None) in self._observers or (task.owner, task.key) in self._observers
                if (
                    not observed and not timing.ended and timing.latest.heartbeat
                    and now - timing.emitted >= timing.latest.heartbeat_interval_seconds
                ):
                    message = timing.latest
                    if not message.throttle_to_heartbeat or timing.updated <= timing.emitted:
                        message = replace(message, state="等待", fields=(
                            *message.fields,
                            ProgressField(f"距该阶段事实更新 {ProgressDuration(now - timing.updated)}"),
                        ))
                    self._emit(task, timing, message, now)

    def register_observer(
        self, owner: str, callback: Callable[[], ProgressMessage | None], *, task_key: str | None = None,
    ) -> None:
        """Reuse the command heartbeat for an owner's current in-memory snapshot."""
        with self._lock:
            self._observers[owner, task_key] = callback

    def finish(self, task: ProgressTask) -> None:
        """Close an explicitly scoped operation without inventing a success event."""
        with self._lock:
            timing = self._tasks.get(task)
            if timing is not None:
                timing.ended = True

    def finish_owner(self, owner: str) -> None:
        with self._lock:
            self._finish_owner(owner)

    def _finish_owner(self, owner: str) -> None:
        for identity in tuple(self._observers):
            if identity[0] == owner:
                del self._observers[identity]
        for task, timing in self._tasks.items():
            if task.owner == owner:
                timing.ended = True

    def report_disk(self, text: str) -> None:
        self(ProgressMessage((ProgressField(text),), task=ProgressTask("启动", "disk", "存储检测")))

    def report_failure(self, context: DownloadFailureContext, error: BaseException) -> None:
        """Expose safe location and cause for a failure that escapes its task."""
        self(ProgressMessage(
            (
                ProgressField(f"阶段 {context.stage}", ProgressLevel.ERROR),
                ProgressField(f"诊断 {HistoryFailureDetail(error)}", ProgressLevel.ERROR),
            ),
            task=ProgressTask("sync", f"failure:{context.stage}", "失败诊断"),
            state="失败",
            finished=True,
        ))

    def run(self, owner: str, operation: Callable[[], _Result]) -> _Result:
        try:
            return operation()
        finally:
            self.finish_owner(owner)

    @contextmanager
    def keep_alive(self, *, shutdown: ManualCancellationScope) -> Iterator[None]:
        """Own observation under the command's existing cancellation deadline."""
        timer = ProgressHeartbeat[bool](lambda tick: self.heartbeat(), interval_seconds=1.0)
        timer.__enter__()
        try:
            timer(True)
            yield
        finally:
            deadline = shutdown.shutdown_deadline()
            step = timer.stop(deadline)
            shutdown.record_shutdown(step)
            if step.completed:
                acquired = self._lock.acquire(timeout=deadline.remaining_seconds())
                shutdown.record_shutdown(ShutdownStep("sync_progress_state", acquired, not acquired and deadline.expired))
                if not acquired:
                    raise RuntimeError("sync_progress_shutdown_incomplete")
                try:
                    self._tasks.clear()
                    self._observers.clear()
                finally:
                    self._lock.release()
            else:
                raise RuntimeError("sync_progress_shutdown_incomplete")
            if timer.failure is not None and sys.exc_info()[0] is None:
                raise timer.failure


__all__ = ["SyncProgress"]
