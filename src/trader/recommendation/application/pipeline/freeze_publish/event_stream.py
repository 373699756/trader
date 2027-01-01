"""Bounded non-blocking event publication for all strategies."""

from __future__ import annotations

import queue
import threading
from collections import deque
from dataclasses import dataclass, field
from datetime import date, datetime
from typing import Literal

from trader.recommendation.application.pipeline.freeze_publish.freeze_coverage import (
    FreezeCoverage,
    ScoredFreezeCoverage,
)
from trader.recommendation.application.pipeline.freeze_publish.freeze_events import FreezeCommitted
from trader.recommendation.domain.evidence.pipeline import RecommendationPipelineStatus
from trader.recommendation.domain.publication.freeze_identity import (
    FreezeItem,
    FreezeOverlay,
    FreezeQuote,
    LongProjection,
    SelectionDiagnostics,
    VisibleScoredSeats,
)
from trader.recommendation.domain.publication.historical_pipeline import HistoricalPipelineAudit
from trader.recommendation.domain.publication.model_use import ModelUse
from trader.recommendation.domain.publication.models import ScoredHeadGap, Strategy
from trader.recommendation.domain.publication.preview import PreviewContext

ResyncReason = Literal[
    "cursor_ahead",
    "cursor_expired",
    "cursor_gap",
    "slow_subscriber",
    "base_mismatch",
    "schema_mismatch",
    "identity_mismatch",
]
EventType = Literal["batch", "freeze", "overlay", "research", "resync_required"]
ResearchSurface = Literal["hotspots", "current"]


@dataclass(frozen=True)
class FreezeReplacementPatch:
    initial_overlay_version: str | None
    observed_at: datetime
    strategy_version: str
    input_versions: tuple[tuple[str, str], ...]
    fusion_mode: str
    coverage: FreezeCoverage
    selection_diagnostics: SelectionDiagnostics | None
    degraded_reasons: tuple[str, ...]
    items: tuple[FreezeItem, ...]
    top_scores: tuple[FreezeItem, ...] = ()
    pipeline: RecommendationPipelineStatus | HistoricalPipelineAudit | None = None
    preview_context: PreviewContext | None = None
    publication_sequence: int = field(kw_only=True)
    filter_reason_counts: tuple[tuple[str, int], ...] = field(kw_only=True)
    model_use: ModelUse | None = field(default=None, kw_only=True)


@dataclass(frozen=True)
class FreezeEventPayload:
    strategy: Strategy
    trade_date: str
    version: str
    content_hash: str | None
    stage: str
    replacement: FreezeReplacementPatch | None
    profile: str | None = None


@dataclass(frozen=True)
class OverlayEventPayload:
    strategy: Strategy
    trade_date: str
    version: str
    parent_version: str
    content_hash: str | None
    projection_version: str
    quotes: tuple[FreezeQuote, ...]
    profile: str | None = None


@dataclass(frozen=True)
class ResyncEventPayload:
    reason: ResyncReason


@dataclass(frozen=True)
class ResearchEventPayload:
    surface: ResearchSurface
    trade_date: date


@dataclass(frozen=True)
class ProfileFreezeBatch:
    profile: str
    freezes: tuple[FreezeEventPayload, ...]
    head_gaps: tuple[ScoredHeadGap, ...] = ()


@dataclass(frozen=True)
class FreezeBatchPayload:
    round_sequence: int
    profiles: tuple[ProfileFreezeBatch, ...]


UnifiedEventPayload = FreezeBatchPayload | FreezeEventPayload | OverlayEventPayload | ResyncEventPayload | ResearchEventPayload


@dataclass(frozen=True)
class UnifiedPublishedEvent:
    sequence: int
    event_type: EventType
    payload: UnifiedEventPayload


@dataclass(frozen=True)
class UnifiedSubscription:
    queue: queue.Queue[UnifiedPublishedEvent]
    replay: tuple[UnifiedPublishedEvent, ...]
    server_sequence_at_open: int
    resync_reason: ResyncReason | None


@dataclass(frozen=True)
class UnifiedEventStreamStatus:
    sequence: int
    history_size: int
    subscriber_count: int
    slow_subscriber_drops: int


class UnifiedSubscriberLimitError(RuntimeError):
    """The event stream has no free bounded subscriber slot."""


class UnifiedFreezeEventStream:
    def __init__(
        self,
        *,
        history_size: int = 256,
        client_queue_size: int = 16,
        subscriber_limit: int = 32,
    ) -> None:
        if min(history_size, client_queue_size, subscriber_limit) < 1:
            raise ValueError("freeze event stream bounds must be positive")
        self._lock = threading.RLock()
        self._history: deque[UnifiedPublishedEvent] = deque(maxlen=history_size)
        self._client_queue_size = client_queue_size
        self._subscriber_limit = subscriber_limit
        self._subscribers: set[queue.Queue[UnifiedPublishedEvent]] = set()
        self._sequence = 0
        self._slow_subscriber_drops = 0

    def publish_committed(self, event: FreezeCommitted, *, profile: str | None = None) -> UnifiedPublishedEvent:
        payload = _freeze_payload(event, profile=profile)
        with self._lock:
            return self._publish_locked("freeze", payload)

    def publish_batch(
        self,
        round_sequence: int,
        events: tuple[tuple[str, tuple[FreezeCommitted, ...]], ...],
        head_gaps: tuple[tuple[str, tuple[ScoredHeadGap, ...]], ...] = (),
    ) -> UnifiedPublishedEvent:
        if round_sequence < 1 or not events:
            raise ValueError("freeze batch requires a positive round and profile events")
        gaps_by_profile = dict(head_gaps)
        payload = FreezeBatchPayload(
            round_sequence,
            tuple(
                ProfileFreezeBatch(
                    profile,
                    tuple(_freeze_payload(item, profile=profile) for item in items),
                    gaps_by_profile.get(profile, ()),
                )
                for profile, items in events
            ),
        )
        with self._lock:
            return self._publish_locked("batch", payload)

    def publish_projection(self, projection: LongProjection) -> UnifiedPublishedEvent:
        if not isinstance(projection, LongProjection):
            raise ValueError("historical snapshots are read-only")
        payload = FreezeEventPayload(
            Strategy.LONG,
            projection.trade_date.isoformat(),
            projection.version,
            None,
            "current",
            None,
        )
        with self._lock:
            return self._publish_locked("freeze", payload)

    def publish_overlay(
        self,
        overlay: FreezeOverlay,
        *,
        parent_version: str,
        profile: str | None = None,
    ) -> UnifiedPublishedEvent:
        if not isinstance(overlay, FreezeOverlay):
            raise ValueError("historical snapshots are read-only")
        projection_version = f"{parent_version}+{overlay.version}"
        payload = OverlayEventPayload(
            overlay.strategy,
            overlay.trade_date.isoformat(),
            overlay.version,
            overlay.parent_version,
            None,
            projection_version,
            overlay.quotes,
            profile,
        )
        with self._lock:
            return self._publish_locked("overlay", payload)

    def publish_research(self, surface: ResearchSurface, day: date) -> UnifiedPublishedEvent:
        with self._lock:
            return self._publish_locked("research", ResearchEventPayload(surface, day))

    def publish_resync(self, reason: ResyncReason) -> UnifiedPublishedEvent:
        with self._lock:
            return self._publish_locked("resync_required", ResyncEventPayload(reason))

    def open_subscription(self, after_sequence: int | None) -> UnifiedSubscription:
        if after_sequence is not None and after_sequence < 0:
            raise ValueError("freeze event cursor cannot be negative")
        subscriber: queue.Queue[UnifiedPublishedEvent] = queue.Queue(maxsize=self._client_queue_size)
        with self._lock:
            if len(self._subscribers) >= self._subscriber_limit:
                raise UnifiedSubscriberLimitError("freeze event subscriber limit reached")
            sequence = self._sequence
            cursor = sequence if after_sequence is None else after_sequence
            replay, reason = self._replay_locked(cursor)
            self._subscribers.add(subscriber)
            return UnifiedSubscription(subscriber, replay, sequence, reason)

    def unsubscribe(self, subscriber: queue.Queue[UnifiedPublishedEvent]) -> None:
        with self._lock:
            self._subscribers.discard(subscriber)

    def is_subscribed(self, subscriber: queue.Queue[UnifiedPublishedEvent]) -> bool:
        with self._lock:
            return subscriber in self._subscribers

    def last_sequence(self) -> int:
        with self._lock:
            return self._sequence

    def status(self) -> UnifiedEventStreamStatus:
        with self._lock:
            return UnifiedEventStreamStatus(
                self._sequence,
                len(self._history),
                len(self._subscribers),
                self._slow_subscriber_drops,
            )

    def _publish_locked(self, event_type: EventType, payload: UnifiedEventPayload) -> UnifiedPublishedEvent:
        self._sequence += 1
        event = UnifiedPublishedEvent(self._sequence, event_type, payload)
        self._history.append(event)
        dropped: list[queue.Queue[UnifiedPublishedEvent]] = []
        for subscriber in self._subscribers:
            try:
                subscriber.put_nowait(event)
            except queue.Full:
                dropped.append(subscriber)
        for subscriber in dropped:
            self._subscribers.discard(subscriber)
        self._slow_subscriber_drops += len(dropped)
        return event

    def _replay_locked(
        self,
        after_sequence: int,
    ) -> tuple[tuple[UnifiedPublishedEvent, ...], ResyncReason | None]:
        if after_sequence > self._sequence:
            return (), "cursor_ahead"
        if after_sequence == self._sequence:
            return (), None
        if not self._history or after_sequence < self._history[0].sequence - 1:
            return (), "cursor_expired"
        replay = tuple(event for event in self._history if event.sequence > after_sequence)
        if tuple(event.sequence for event in replay) != tuple(range(after_sequence + 1, self._sequence + 1)):
            return (), "cursor_gap"
        return replay, None


def _freeze_payload(event: FreezeCommitted, *, profile: str | None = None) -> FreezeEventPayload:
    if not isinstance(event, FreezeCommitted):
        raise ValueError("historical events are read-only")
    freeze = event.projection
    replacement = None
    if freeze is not None:
        top_scores = VisibleScoredSeats(freeze)
        selected = top_scores
        replacement = FreezeReplacementPatch(
            event.initial_overlay_version,
            freeze.observed_at,
            freeze.strategy_version,
            freeze.input_versions,
            freeze.stage,
            ScoredFreezeCoverage(freeze),
            freeze.selection_diagnostics,
            freeze.degraded_reasons,
            selected,
            top_scores,
            freeze.pipeline,
            freeze.preview_context,
            publication_sequence=freeze.sequence,
            filter_reason_counts=freeze.filter_aggregates,
            model_use=freeze.model_use,
        )
    return FreezeEventPayload(
        event.strategy,
        event.trade_date.isoformat(),
        event.freeze_version,
        event.freeze_hash,
        event.stage,
        replacement,
        profile,
    )


__all__ = [
    "FreezeEventPayload",
    "FreezeReplacementPatch",
    "OverlayEventPayload",
    "ResearchEventPayload",
    "ResearchSurface",
    "ResyncEventPayload",
    "ResyncReason",
    "UnifiedFreezeEventStream",
    "UnifiedEventStreamStatus",
    "UnifiedPublishedEvent",
    "UnifiedSubscriberLimitError",
    "UnifiedSubscription",
]
