"""Current snapshot and initial quote handoff, with actual publication receipts."""

from __future__ import annotations

from collections.abc import Callable
from contextlib import ExitStack
from dataclasses import dataclass
from datetime import datetime

from trader.recommendation.application.pipeline.freeze_publish.publication_io import (
    ObservePublicationIo,
    PublicationIoTarget,
    PublicationIoTracker,
)
from trader.recommendation.application.pipeline.freeze_publish.snapshot_publisher import (
    UnifiedFreezeIndex,
    UnifiedFreezePublishResult,
    UnifiedProfilePair,
    UnifiedProfiledPublishResult,
)
from trader.recommendation.application.ports.clock import ClockPort
from trader.recommendation.application.ports.runtime import FreezeBuilderPort
from trader.recommendation.application.runtime.schedule import ShanghaiNow
from trader.recommendation.application.runtime.trading_session import SessionGuard, SessionLease, StaleSessionError
from trader.recommendation.domain.evidence.pipeline import StageState
from trader.recommendation.domain.publication.freeze_identity import FreezeIdentity, FreezeOverlay, ScoredFreeze
from trader.recommendation.domain.publication.models import ScoredHeadGap, Strategy


@dataclass(frozen=True)
class PreparedCurrentPair:
    profile: str
    index: UnifiedFreezeIndex
    freezes: tuple[ScoredFreeze, ...]
    overlays: tuple[FreezeOverlay, ...]
    expected_versions: tuple[str | None, ...]
    publication_io: PublicationIoTracker | None
    sessions: tuple[SessionLease | None, ...]
    clock: ClockPort
    publish_before: datetime | None
    head_gaps: tuple[ScoredHeadGap, ...] = ()


def PublishCurrentBatch(
    pairs: tuple[PreparedCurrentPair, ...],
    publish_allowed: Callable[[], bool] = lambda: True,
) -> UnifiedProfiledPublishResult:
    def publication_rejection() -> str | None:
        # Called by the index under the shared transaction lock, after all waits.
        if any(
            pair.publish_before is not None and ShanghaiNow(pair.clock.now()) >= pair.publish_before
            for pair in pairs
        ):
            return "publication_window_closed"
        return None if publish_allowed() else "round_timeout"

    with ExitStack() as stack:
        try:
            for pair in sorted(pairs, key=lambda item: item.profile):
                for session in pair.sessions:
                    stack.enter_context(SessionGuard(session))
        except StaleSessionError:
            return UnifiedProfiledPublishResult(False, "stale_session_generation")
        observations = tuple(
            (
                pair,
                tuple(
                    stack.enter_context(
                        ObservePublicationIo(pair.publication_io, "current_publish", PublicationIoTarget.freeze(item))
                    )
                    for item in pair.freezes
                ),
            )
            for pair in pairs
        )
        result = UnifiedFreezeIndex.publish_scored_batch(
            tuple(
                UnifiedProfilePair(
                    pair.profile, pair.index, pair.freezes, pair.overlays, pair.expected_versions, pair.head_gaps,
                )
                for pair in pairs
            ),
            publication_rejection,
        )
        for pair, profile_observations in observations:
            for observation, freeze in zip(profile_observations, pair.freezes, strict=True):
                observation.reason = result.reason
                observation.state = StageState.READY if result.accepted else StageState.FAILED
                observation.output_version = freeze.version if result.accepted else None
        return result


def PublishCurrentSnapshot(
    index: UnifiedFreezeIndex,
    builder: FreezeBuilderPort,
    identity: FreezeIdentity,
    *,
    expected_version: str | None,
    publication_io: PublicationIoTracker | None,
) -> UnifiedFreezePublishResult:
    if not isinstance(identity, ScoredFreeze):
        return index.publish(identity, expected_version=expected_version)
    with ObservePublicationIo(publication_io, "current_publish", PublicationIoTarget.freeze(identity)) as observation:
        overlay = builder.initial_overlay(identity)
        result = index.publish_scored(identity, overlay, expected_version=expected_version)
        observation.reason = result.reason
        observation.state = StageState.READY if result.accepted else StageState.FAILED
        observation.output_version = identity.version if result.accepted else None
        return result
