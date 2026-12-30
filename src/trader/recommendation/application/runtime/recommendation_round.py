"""Coordinate one deadline and one atomic publication across enabled profiles."""

from __future__ import annotations

import math
import threading
import time
from collections.abc import Callable
from contextlib import AbstractContextManager
from dataclasses import dataclass
from datetime import datetime

from trader.infra.sqlite_observation import SQLiteActivity, SQLiteObservation
from trader.recommendation.application.pipeline.freeze_publish.current_publisher import (
    PreparedCurrentPair,
    PublishCurrentBatch,
)
from trader.recommendation.application.pipeline.freeze_publish.freeze_events import FreezeCommitted
from trader.recommendation.application.pipeline.freeze_publish.snapshot_publisher import (
    UnifiedPairedPublishResult,
    UnifiedProfiledPublishResult,
)
from trader.recommendation.application.runtime.cadence import PipelineTask, ScheduledPipelineTask
from trader.recommendation.application.runtime.round_inputs import ProfileRoundInputs, RoundInputs
from trader.recommendation.domain.publication.models import ScoredHeadGap

ROUND_TIMEOUT_SECONDS = 180.0


@dataclass(frozen=True)
class RoundAdmission:
    sequence: int
    tasks: tuple[ScheduledPipelineTask, ...]
    started_monotonic: float
    deadline_monotonic: float


@dataclass(frozen=True)
class RecommendationRoundStatus:
    sequence: int
    profiles: tuple[str, ...]
    outcome: str
    finished: bool
    elapsed_ms: float
    cleanup_ms: float
    pending_profiles: tuple[str, ...]
    running_profiles: tuple[str, ...]
    staged_profiles: tuple[str, ...]
    database: SQLiteActivity


class RecommendationRounds:
    """Prevent overlap and expose only a complete, reader-atomic profile batch."""

    def __init__(
        self,
        *,
        monotonic: Callable[[], float] = time.monotonic,
        round_timeout_seconds: float = ROUND_TIMEOUT_SECONDS,
        publish_batch: Callable[
            [tuple[PreparedCurrentPair, ...], Callable[[], bool]], UnifiedProfiledPublishResult
        ] = PublishCurrentBatch,
        publish_batch_event: Callable[
            [int, tuple[tuple[str, tuple[FreezeCommitted, ...]], ...], tuple[tuple[str, tuple[ScoredHeadGap, ...]], ...]],
            object,
        ] | None = None,
    ) -> None:
        if not math.isfinite(round_timeout_seconds) or not 0.0 < round_timeout_seconds <= ROUND_TIMEOUT_SECONDS:
            raise ValueError(f"recommendation round timeout must be within {ROUND_TIMEOUT_SECONDS:g} seconds")
        self._condition = threading.Condition()
        self._profiles: list[str] = []
        self._prepare_publication: dict[str, Callable[[], None]] = {}
        self._sequence = 0
        self._current_admission: RoundAdmission | None = None
        self._deferred_tasks: dict[PipelineTask, ScheduledPipelineTask] = {}
        self._pending: set[str] = set()
        self._collecting: set[str] = set()
        self._preparing: set[str] = set()
        self._running: set[str] = set()
        self._staged: dict[str, PreparedCurrentPair] = {}
        self._publication: UnifiedProfiledPublishResult | None = None
        self._commit_started: float | None = None
        self._cancelled = False
        self._inputs_pending = False
        self._scoring_inputs_changed = False
        self._inputs: RoundInputs | None = None
        self._observation = SQLiteObservation()
        self._round_profiles: tuple[str, ...] = ()
        self._outcome = "running"
        self._revoked_at: float | None = None
        self._last_status: RecommendationRoundStatus | None = None
        self._monotonic = monotonic
        self._round_timeout_seconds = round_timeout_seconds
        self._publish_batch = publish_batch
        self._publish_batch_event = publish_batch_event

    def register(self, profile: str, prepare_publication: Callable[[], None] | None = None) -> None:
        with self._condition:
            if self._current_admission is not None or profile in self._profiles:
                raise ValueError("recommendation round profile registration is invalid")
            self._profiles.append(profile)
            if prepare_publication is not None:
                self._prepare_publication[profile] = prepare_publication

    def enter(self, profile: str, tasks: tuple[ScheduledPipelineTask, ...]) -> RoundAdmission | None:
        with self._condition:
            if profile not in self._profiles:
                return None
            self._expire_locked()
            self._close_finished_locked()
            if self._current_admission is not None:
                self._remember_deferred_tasks_locked(tasks)
            if self._current_admission is None:
                if not tasks:
                    return None
                for prepare in self._prepare_publication.values():
                    prepare()
                tasks = self._take_deferred_tasks_locked(tasks)
                self._sequence += 1
                started = self._monotonic()
                self._current_admission = RoundAdmission(
                    self._sequence,
                    tasks,
                    started,
                    started + self._round_timeout_seconds,
                )
                self._pending = set(self._profiles)
                self._round_profiles = tuple(self._profiles)
                self._observation = SQLiteObservation(on_drained=self._workers_drained)
                self._outcome = "running"
                self._revoked_at = None
                self._cancelled = False
                self._inputs_pending = False
                self._scoring_inputs_changed = False
                self._staged.clear()
                self._publication = None
                self._commit_started = None
                sequence = self._sequence
                self._inputs = RoundInputs(tuple(self._profiles), lambda: self.remaining_seconds(sequence))
            if self._cancelled or profile not in self._pending:
                return None
            self._pending.remove(profile)
            self._collecting.add(profile)
            self._preparing.add(profile)
            self._running.add(profile)
            return self._current_admission

    def _remember_deferred_tasks_locked(self, tasks: tuple[ScheduledPipelineTask, ...]) -> None:
        admission = self._current_admission
        if admission is None:
            return
        for task in tasks:
            covered = {item.task for item in admission.tasks if _same_task_scope(item, task)}
            if PipelineTask.FULL_MARKET in covered:
                covered.add(PipelineTask.CANDIDATE_QUOTES)
            if task.task in covered:
                continue
            self._retain_deferred_task_locked(task)

    def _retain_deferred_task_locked(self, task: ScheduledPipelineTask) -> None:
        previous = self._deferred_tasks.get(task.task)
        if previous is None or _task_order(task) > _task_order(previous):
            self._deferred_tasks[task.task] = task

    def _take_deferred_tasks_locked(
        self, tasks: tuple[ScheduledPipelineTask, ...]
    ) -> tuple[ScheduledPipelineTask, ...]:
        # Due work omitted by a busy round belongs to the next admission, never
        # to the immutable task cut already shared by its participating heads.
        pending = {item.task: item for item in self._deferred_tasks.values() if _same_task_scope(item, tasks[0])}
        self._deferred_tasks.clear()
        for task in tasks:
            previous = pending.get(task.task)
            if previous is None or _task_order(task) >= _task_order(previous):
                pending[task.task] = task
        return tuple(pending.values())

    def observe(self, sequence: int) -> AbstractContextManager[None]:
        with self._condition:
            if self._current_admission is None or self._current_admission.sequence != sequence:
                raise ValueError("round_observation_identity_missing")
            return self._observation.bind()

    def status(self) -> RecommendationRoundStatus | None:
        latest, _ = self.status_with_last_finished()
        return latest

    def status_with_last_finished(self) -> tuple[RecommendationRoundStatus | None, RecommendationRoundStatus | None]:
        """Read the active-or-latest round and the last fully drained round atomically."""
        with self._condition:
            # Observing status must not expire work or mutate scheduler state.
            latest = self._snapshot_locked() if self._current_admission is not None else self._last_status
            return latest, self._last_status

    def _snapshot_locked(self, *, finished: bool = False) -> RecommendationRoundStatus:
        admission = self._current_admission
        if admission is None:
            raise RuntimeError("round_status_identity_missing")
        now = self._monotonic()
        return RecommendationRoundStatus(
            admission.sequence, self._round_profiles, self._outcome, finished,
            max(0.0, now - admission.started_monotonic) * 1000,
            max(0.0, now - self._revoked_at) * 1000 if self._revoked_at is not None else 0.0,
            tuple(sorted(self._pending)), tuple(sorted(self._running)), tuple(sorted(self._staged)),
            self._observation.snapshot(),
        )

    def inputs(self, profile: str, sequence: int | None) -> ProfileRoundInputs | None:
        with self._condition:
            if sequence is None:
                return None
            if self._current_admission is None or self._current_admission.sequence != sequence or self._inputs is None:
                raise ValueError("round_input_identity_missing")
            return ProfileRoundInputs(profile, self._inputs)

    def cancelled(self, sequence: int) -> bool:
        with self._condition:
            self._expire_locked()
            return self._current_admission is None or self._current_admission.sequence != sequence or self._cancelled

    def remaining_seconds(self, sequence: int) -> float:
        with self._condition:
            if self._current_admission is None or self._current_admission.sequence != sequence or self._cancelled:
                return 0.0
            return max(0.0, self._current_admission.deadline_monotonic - self._monotonic())

    def defer(self, sequence: int) -> bool:
        """Cancel a pending-input attempt so every admitted preview can retry."""
        with self._condition:
            if self._current_admission is None or self._current_admission.sequence != sequence:
                return False
            if self._inputs_pending:
                return True
            if not self._matches_locked(sequence):
                return False
            self._inputs_pending = True
            self._cancel_locked("waiting_inputs")
            return True

    def inputs_pending(self, sequence: int) -> bool:
        with self._condition:
            return self._current_admission is not None and self._current_admission.sequence == sequence and self._inputs_pending

    def prepared(self, profile: str, sequence: int, inputs_changed: bool) -> bool | None:
        """Return the shared change decision once all profiles arrive, or None on cancellation."""
        with self._condition:
            if not self._matches_locked(sequence):
                return None
            self._scoring_inputs_changed |= inputs_changed
            if not self._wait_for_collection_locked(profile, sequence, self._preparing):
                return None
            return self._scoring_inputs_changed

    def collected(self, profile: str, sequence: int) -> bool:
        with self._condition:
            return self._matches_locked(sequence) and self._wait_for_collection_locked(profile, sequence, self._collecting)

    def stage(
        self, profile: str, sequence: int, pair: PreparedCurrentPair, *,
        record_duration: Callable[[str, float], None] | None = None,
    ) -> UnifiedPairedPublishResult:
        with self._condition:
            if (
                pair.profile != profile
                or profile not in self._running
                or profile in self._staged
                or not self._matches_locked(sequence)
            ):
                return UnifiedPairedPublishResult(False, "round_cancelled")
            admission = self._current_admission
            assert admission is not None
            ready_at = self._monotonic()
            self._staged[profile] = pair
            self._condition.notify_all()
            try:
                if len(self._staged) == len(self._profiles):
                    self._commit_locked(sequence, record_duration)
                while self._publication is None and self._matches_locked(sequence):
                    remaining = self._remaining_locked()
                    if remaining <= 0.0:
                        self._cancel_locked("timeout")
                        break
                    self._condition.wait(remaining)
            finally:
                if record_duration is not None:
                    wait_end = self._commit_started if self._commit_started is not None else self._revoked_at
                    if wait_end is None:
                        wait_end = self._monotonic()
                    record_duration(f"round_profile_ready:{profile}", (ready_at - admission.started_monotonic) * 1000)
                    record_duration(f"round_peer_wait:{profile}", (wait_end - ready_at) * 1000)
            publication = self._publication
            if publication is None or not publication.accepted:
                return UnifiedPairedPublishResult(
                    False, publication.reason if publication is not None else "round_timeout"
                )
            events = dict(publication.events).get(profile)
            if events is None:
                return UnifiedPairedPublishResult(False, "profile_publication_missing")
            return UnifiedPairedPublishResult(True, publication.reason, events)

    def _commit_locked(self, sequence: int, record_duration: Callable[[str, float], None] | None) -> None:
        if not self._matches_locked(sequence) or self._remaining_locked() <= 0.0:
            self._cancel_locked("timeout")
            return
        pairs = tuple(self._staged[profile] for profile in self._profiles)
        self._commit_started = self._monotonic()
        try:
            publication = self._publish_batch(pairs, lambda: self._remaining_locked() > 0.0)
            self._publication = publication
            self._outcome = "published" if publication.accepted else publication.reason
        except BaseException:
            # Release staged peers before propagating the original failure to
            # the worker's diagnostics. Notifications after commit are separate.
            self._publication = UnifiedProfiledPublishResult(False, "round_publication_failed")
            self._cancel_locked("round_publication_failed")
            raise
        finally:
            if record_duration is not None:
                record_duration("round_batch_commit", (self._monotonic() - self._commit_started) * 1000)
        if (
            publication.accepted and self._publish_batch_event is not None
            and (publication.head_gaps or any(items for _, items in publication.events))
        ):
            started = self._monotonic()
            try:
                self._publish_batch_event(sequence, publication.events, publication.head_gaps)
            finally:
                if record_duration is not None:
                    record_duration("round_batch_event", (self._monotonic() - started) * 1000)

    def _wait_for_collection_locked(self, profile: str, sequence: int, remaining_profiles: set[str]) -> bool:
        remaining_profiles.discard(profile)
        self._condition.notify_all()
        while self._pending or remaining_profiles:
            remaining = self._remaining_locked()
            if remaining <= 0.0:
                self._cancel_locked("timeout")
                return False
            self._condition.wait(remaining)
            if not self._matches_locked(sequence):
                return False
        return True

    def finish(self, profile: str, sequence: int) -> None:
        with self._condition:
            if self._current_admission is None or self._current_admission.sequence != sequence:
                return
            if self._remaining_locked() <= 0.0:
                self._cancel_locked("timeout")
            if profile in self._running and profile not in self._staged:
                self._cancel_locked()
            self._pending.discard(profile)
            self._collecting.discard(profile)
            self._preparing.discard(profile)
            self._running.discard(profile)
            self._close_finished_locked()

    def release_unqueued(self, profile: str, sequence: int) -> None:
        """Return an unqueued admission's tasks before releasing its round slot."""
        with self._condition:
            if self._current_admission is not None and self._current_admission.sequence == sequence and profile in self._running:
                for task in self._current_admission.tasks:
                    self._retain_deferred_task_locked(task)
            self.finish(profile, sequence)

    def withdraw(self, profile: str) -> None:
        with self._condition:
            if profile in self._profiles:
                self._profiles.remove(profile)
            if not self._profiles:
                self._deferred_tasks.clear()
            self._prepare_publication.pop(profile, None)
            admitted = profile in self._pending or profile in self._running
            self._pending.discard(profile)
            if admitted:
                self._cancel_locked()
            self._close_finished_locked()

    def _matches_locked(self, sequence: int) -> bool:
        self._expire_locked()
        return self._current_admission is not None and self._current_admission.sequence == sequence and not self._cancelled

    def _remaining_locked(self) -> float:
        if self._current_admission is None:
            return 0.0
        return max(0.0, self._current_admission.deadline_monotonic - self._monotonic())

    def _expire_locked(self) -> None:
        if self._current_admission is not None and self._remaining_locked() <= 0.0:
            self._cancel_locked("timeout")
            self._close_finished_locked()

    def _cancel_locked(self, reason: str = "cancelled") -> None:
        if not self._cancelled and self._outcome != "published":
            self._outcome = reason
            self._revoked_at = self._monotonic()
        self._cancelled = True
        self._pending.clear()
        self._condition.notify_all()

    def _close_finished_locked(self) -> None:
        if not self._pending and not self._running and self._observation.snapshot().worker_inflight == 0:
            if self._current_admission is not None:
                self._last_status = self._snapshot_locked(finished=True)
            self._current_admission = None
            self._inputs = None
            self._collecting.clear()
            self._preparing.clear()
            self._staged.clear()
            self._publication = None
        self._condition.notify_all()

    def _workers_drained(self) -> None:
        with self._condition:
            self._close_finished_locked()


def _same_task_scope(first: ScheduledPipelineTask, second: ScheduledPipelineTask) -> bool:
    return (
        first.scheduled_at.date() == second.scheduled_at.date()
        and first.phase is second.phase
        and first.session == second.session
    )


def _task_order(task: ScheduledPipelineTask) -> tuple[int, datetime]:
    return task.session.generation if task.session is not None else 0, task.scheduled_at


__all__ = ["ROUND_TIMEOUT_SECONDS", "RecommendationRounds", "RecommendationRoundStatus", "RoundAdmission"]
