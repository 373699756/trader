"""Thread-safe current, formal, and quote-overlay snapshot publisher."""

from __future__ import annotations

import threading
from collections.abc import Callable
from dataclasses import dataclass
from datetime import date, datetime
from typing import Literal
from zoneinfo import ZoneInfo

from trader.recommendation.application.pipeline.freeze_publish.freeze_events import (
    BuildFreezeCommitted,
    FreezeCommitted,
)
from trader.recommendation.domain.publication.freeze_identity import (
    CommittedFreezeRecord,
    DisplayQuoteCodes,
    FormalScoredFreeze,
    FreezeIdentity,
    FreezeOverlay,
    IdentityCodes,
    IsPreviewFreeze,
    LongProjection,
    ScoredFreeze,
)
from trader.recommendation.domain.publication.models import ScoredHeadGap, Strategy


@dataclass(frozen=True)
class UnifiedFreezePublishResult:
    accepted: bool
    reason: str
    event: FreezeCommitted | None = None


@dataclass(frozen=True)
class UnifiedPairedPublishResult:
    accepted: bool
    reason: str
    events: tuple[FreezeCommitted, ...] = ()


@dataclass(frozen=True)
class UnifiedProfilePair:
    profile: str
    index: UnifiedFreezeIndex
    freezes: tuple[ScoredFreeze, ...]
    overlays: tuple[FreezeOverlay, ...]
    expected_versions: tuple[str | None, ...]
    head_gaps: tuple[ScoredHeadGap, ...] = ()


@dataclass(frozen=True)
class UnifiedProfiledPublishResult:
    accepted: bool
    reason: str
    events: tuple[tuple[str, tuple[FreezeCommitted, ...]], ...] = ()
    head_gaps: tuple[tuple[str, tuple[ScoredHeadGap, ...]], ...] = ()


@dataclass(frozen=True)
class UnifiedOverlayPublishResult:
    accepted: bool
    reason: str


@dataclass(frozen=True)
class UnifiedFreezeSnapshot:
    current: FreezeIdentity | None
    overlay: FreezeOverlay | None
    formal: CommittedFreezeRecord | None
    head_gap: ScoredHeadGap | None = None


@dataclass(frozen=True)
class UnifiedFreezeSealResult:
    accepted: bool
    reason: str
    freeze: ScoredFreeze | None = None
    source: Literal["current", "explicit"] | None = None


@dataclass(frozen=True)
class _UnifiedFreezeSeal:
    boundary_at: datetime
    source_version: str
    freeze: ScoredFreeze
    source: Literal["current", "explicit"]


@dataclass(frozen=True)
class _ScoredPublishCheck:
    current: FreezeIdentity | None
    seal: _UnifiedFreezeSeal | None
    closed: tuple[date, datetime] | None
    freeze: ScoredFreeze
    overlay: FreezeOverlay
    expected_version: str | None


class UnifiedFreezeIndex:
    """Expected-version CAS for scored currents, overlays, and formal records."""

    def __init__(self, *, transaction_lock: threading.RLock | None = None) -> None:
        self._lock = transaction_lock or threading.RLock()
        self._current: dict[Strategy, FreezeIdentity] = {}
        self._overlays: dict[Strategy, FreezeOverlay] = {}
        self._seals: dict[Strategy, _UnifiedFreezeSeal] = {}
        self._formal: dict[Strategy, CommittedFreezeRecord] = {}
        self._closed: dict[Strategy, tuple[date, datetime]] = {}
        self._head_gaps: dict[Strategy, ScoredHeadGap] = {}
        self._model_adoptions: dict[Strategy, tuple[str, datetime]] = {}

    def model_adopted_at(self, strategy: Strategy, model_hash: str) -> datetime | None:
        with self._lock:
            previous = self._model_adoptions.get(strategy)
            return previous[1] if previous is not None and previous[0] == model_hash else None

    def _adoption_rejection(self, freeze: FreezeIdentity) -> str | None:
        if isinstance(freeze, ScoredFreeze) and freeze.model_use is not None:
            previous = self.model_adopted_at(freeze.strategy, freeze.model_use.model_hash)
            if previous is not None and previous != freeze.model_use.adopted_at:
                return "cas_mismatch"
        return None

    def _set_current(self, identity: FreezeIdentity) -> None:
        self._current[identity.strategy] = identity
        if isinstance(identity, ScoredFreeze) and identity.model_use is not None:
            self._model_adoptions[identity.strategy] = identity.model_use.model_hash, identity.model_use.adopted_at

    def publish(
        self,
        identity: FreezeIdentity,
        *,
        expected_version: str | None,
    ) -> UnifiedFreezePublishResult:
        if not isinstance(identity, (ScoredFreeze, LongProjection)):
            raise ValueError("historical snapshots are read-only")
        with self._lock:
            current = self._current.get(identity.strategy)
            if isinstance(identity, ScoredFreeze) and identity.stage == "hybrid" and identity.strategy in self._head_gaps:
                return UnifiedFreezePublishResult(False, "scored_head_retained")
            seal = self._seals.get(identity.strategy)
            if seal is not None and seal.freeze.trade_date == identity.trade_date:
                return UnifiedFreezePublishResult(False, "freeze_sealed")
            closed = self._closed.get(identity.strategy)
            if closed is not None and closed[0] == identity.trade_date:
                return UnifiedFreezePublishResult(False, "freeze_closed")
            rejection = _identity_rejection(current, identity, expected_version) or self._adoption_rejection(identity)
            if rejection is not None:
                return UnifiedFreezePublishResult(False, rejection)
            self._set_current(identity)
            self._head_gaps.pop(identity.strategy, None)
            if current is not None and identity.trade_date > current.trade_date:
                self._seals.pop(identity.strategy, None)
                self._formal.pop(identity.strategy, None)
                self._closed.pop(identity.strategy, None)
            overlay = self._overlays.get(identity.strategy)
            if overlay is not None and overlay.parent_version != identity.version:
                self._overlays.pop(identity.strategy, None)
            event = BuildFreezeCommitted(identity) if isinstance(identity, ScoredFreeze) else None
            return UnifiedFreezePublishResult(True, "accepted", event)

    def publish_scored(
        self,
        freeze: ScoredFreeze,
        initial_overlay: FreezeOverlay,
        *,
        expected_version: str | None,
    ) -> UnifiedFreezePublishResult:
        """Publish a scored identity and its complete same-batch quote view atomically."""
        if not isinstance(freeze, ScoredFreeze) or not isinstance(initial_overlay, FreezeOverlay):
            raise ValueError("historical snapshots are read-only")
        with self._lock:
            current = self._current.get(freeze.strategy)
            if freeze.stage == "hybrid" and freeze.strategy in self._head_gaps:
                return UnifiedFreezePublishResult(False, "scored_head_retained")
            rejection = _scored_rejection(
                _ScoredPublishCheck(
                    current,
                    self._seals.get(freeze.strategy),
                    self._closed.get(freeze.strategy),
                    freeze,
                    initial_overlay,
                    expected_version,
                )
            ) or self._adoption_rejection(freeze)
            if rejection is not None:
                return UnifiedFreezePublishResult(False, rejection)
            self._set_current(freeze)
            self._overlays[freeze.strategy] = initial_overlay
            self._head_gaps.pop(freeze.strategy, None)
            if current is not None and freeze.trade_date > current.trade_date:
                self._seals.pop(freeze.strategy, None)
                self._formal.pop(freeze.strategy, None)
                self._closed.pop(freeze.strategy, None)
            return UnifiedFreezePublishResult(
                True,
                "accepted",
                BuildFreezeCommitted(freeze, initial_overlay_version=initial_overlay.version),
            )

    def publish_scored_pair(
        self,
        freezes: tuple[ScoredFreeze, ScoredFreeze],
        overlays: tuple[FreezeOverlay, FreezeOverlay],
        expected_versions: tuple[str | None, str | None],
    ) -> UnifiedPairedPublishResult:
        """Validate both scored currents before changing either strategy."""
        if any(not isinstance(freeze, ScoredFreeze) for freeze in freezes):
            raise ValueError("historical snapshots are read-only")
        if tuple(freeze.strategy for freeze in freezes) != (Strategy.TOMORROW, Strategy.D25):
            raise ValueError("paired publication requires tomorrow and d25 in order")
        if freezes[0].trade_date != freezes[1].trade_date:
            raise ValueError("paired publication requires one trade date")
        result = self.publish_scored_batch((UnifiedProfilePair("default", self, freezes, overlays, expected_versions),))
        if not result.accepted:
            return UnifiedPairedPublishResult(False, result.reason)
        return UnifiedPairedPublishResult(True, result.reason, result.events[0][1])

    @staticmethod
    def publish_scored_batch(
        pairs: tuple[UnifiedProfilePair, ...],
        publication_rejection: Callable[[], str | None] = lambda: None,
    ) -> UnifiedProfiledPublishResult:
        """Validate and replace every profile pair under one reader-visible lock."""

        if not pairs or len({pair.profile for pair in pairs}) != len(pairs):
            raise ValueError("profiled publication requires unique profiles")
        trade_dates = {freeze.trade_date for pair in pairs for freeze in pair.freezes}
        trade_dates.update(gap.trade_date for pair in pairs for gap in pair.head_gaps)
        if len(trade_dates) > 1:
            raise ValueError("profiled publication requires one trade date")
        transaction_lock = pairs[0].index._lock
        if any(pair.index._lock is not transaction_lock for pair in pairs):
            raise ValueError("profiled publication requires one transaction lock")
        with transaction_lock:
            for pair in pairs:
                rejection = pair.index._paired_rejection_locked(
                    pair.freezes, pair.overlays, pair.expected_versions
                )
                if rejection is not None:
                    return UnifiedProfiledPublishResult(False, rejection)
                strategies = tuple(freeze.strategy for freeze in pair.freezes) + tuple(gap.strategy for gap in pair.head_gaps)
                if len(set(strategies)) != len(strategies) or any(strategy is Strategy.LONG for strategy in strategies):
                    raise ValueError("profiled publication must report one outcome per scored strategy")
                for gap in pair.head_gaps:
                    current = pair.index._current.get(gap.strategy)
                    formal = pair.index._formal.get(gap.strategy)
                    sealed = pair.index._seals.get(gap.strategy)
                    if current is not None and current.trade_date > gap.trade_date:
                        return UnifiedProfiledPublishResult(False, "stale_scored_head_gap")
                    if sealed is not None and sealed.freeze.trade_date == gap.trade_date:
                        return UnifiedProfiledPublishResult(False, "freeze_sealed")
                    if formal is not None and formal.trade_date == gap.trade_date:
                        return UnifiedProfiledPublishResult(False, "freeze_closed")
            # Materialize every event before checking the final deadline or changing any index.
            published = tuple((pair.profile, _scored_pair_events(pair.freezes, pair.overlays)) for pair in pairs)
            rejection = publication_rejection()
            if rejection is not None:
                return UnifiedProfiledPublishResult(False, rejection)
            for pair in pairs:
                pair.index._apply_scored_pair_locked(pair.freezes, pair.overlays)
                for gap in pair.head_gaps:
                    pair.index._head_gaps[gap.strategy] = gap
            return UnifiedProfiledPublishResult(
                True, "accepted", published, tuple((pair.profile, pair.head_gaps) for pair in pairs if pair.head_gaps),
            )

    def _paired_rejection_locked(
        self,
        freezes: tuple[ScoredFreeze, ...],
        overlays: tuple[FreezeOverlay, ...],
        expected_versions: tuple[str | None, ...],
    ) -> str | None:
        if any(not isinstance(freeze, ScoredFreeze) for freeze in freezes):
            raise ValueError("historical snapshots are read-only")
        if tuple(freeze.strategy for freeze in freezes) not in {(), (Strategy.TOMORROW,), (Strategy.D25,), (Strategy.TOMORROW, Strategy.D25)}:
            raise ValueError("profiled publication may only include one freeze per ready scored strategy")
        if len({freeze.trade_date for freeze in freezes}) > 1:
            raise ValueError("profiled publication requires one trade date")
        for freeze, overlay, expected_version in zip(freezes, overlays, expected_versions, strict=True):
            if freeze.stage == "hybrid" and freeze.strategy in self._head_gaps:
                return "scored_head_retained"
            rejection = _scored_rejection(
                _ScoredPublishCheck(
                    self._current.get(freeze.strategy),
                    self._seals.get(freeze.strategy),
                    self._closed.get(freeze.strategy),
                    freeze,
                    overlay,
                    expected_version,
                )
            ) or self._adoption_rejection(freeze)
            if rejection is not None:
                return rejection
        return None

    def _apply_scored_pair_locked(
        self,
        freezes: tuple[ScoredFreeze, ...],
        overlays: tuple[FreezeOverlay, ...],
    ) -> None:
        for freeze, overlay in zip(freezes, overlays, strict=True):
            current = self._current.get(freeze.strategy)
            self._set_current(freeze)
            self._overlays[freeze.strategy] = overlay
            self._head_gaps.pop(freeze.strategy, None)
            if current is not None and freeze.trade_date > current.trade_date:
                self._seals.pop(freeze.strategy, None)
                self._formal.pop(freeze.strategy, None)
                self._closed.pop(freeze.strategy, None)

    def publish_overlay(
        self,
        overlay: FreezeOverlay,
        *,
        expected_version: str | None,
    ) -> UnifiedOverlayPublishResult:
        if not isinstance(overlay, FreezeOverlay):
            raise ValueError("historical snapshots are read-only")
        with self._lock:
            current = self._current.get(overlay.strategy)
            if overlay.strategy in self._head_gaps:
                return UnifiedOverlayPublishResult(False, "scored_head_retained")
            existing = self._overlays.get(overlay.strategy)
            rejection = _overlay_rejection(current, existing, overlay, expected_version)
            if rejection is not None:
                return UnifiedOverlayPublishResult(False, rejection)
            self._overlays[overlay.strategy] = overlay
            return UnifiedOverlayPublishResult(True, "accepted")

    @property
    def next_scored_sequence(self) -> int:
        with self._lock:
            return (
                max(
                    (
                        freeze.sequence
                        for strategy in (Strategy.TOMORROW, Strategy.D25)
                        if isinstance((freeze := self._current.get(strategy)), ScoredFreeze)
                    ),
                    default=0,
                )
                + 1
            )

    def snapshot(self, strategy: Strategy) -> UnifiedFreezeSnapshot:
        with self._lock:
            return UnifiedFreezeSnapshot(
                self._current.get(strategy),
                self._overlays.get(strategy),
                self._formal.get(strategy),
                self._head_gaps.get(strategy),
            )

    @staticmethod
    def snapshot_batch(
        indexes: tuple[UnifiedFreezeIndex, ...],
    ) -> tuple[tuple[UnifiedFreezeSnapshot, UnifiedFreezeSnapshot], ...]:
        """Capture immutable references under the same transaction as publication."""
        if not indexes or any(index._lock is not indexes[0]._lock for index in indexes):
            raise ValueError("current_batch_requires_shared_transaction")
        with indexes[0]._lock:
            return tuple(
                (index.snapshot(Strategy.TOMORROW), index.snapshot(Strategy.D25))
                for index in indexes
            )

    def is_sealed(self, strategy: Strategy, trade_date: date) -> bool:
        with self._lock:
            seal = self._seals.get(strategy)
            return seal is not None and seal.freeze.trade_date == trade_date

    def is_closed(self, strategy: Strategy, trade_date: date) -> bool:
        with self._lock:
            closed = self._closed.get(strategy)
            return closed is not None and closed[0] == trade_date

    def close_for_date(self, strategy: Strategy, trade_date: date, *, boundary_at: datetime) -> bool:
        with self._lock:
            if (
                boundary_at.tzinfo is None
                or boundary_at.utcoffset() is None
                or not (isinstance(boundary_at.tzinfo, ZoneInfo) and boundary_at.tzinfo.key == "Asia/Shanghai")
            ):
                raise ValueError("freeze close boundary must use Asia/Shanghai")
            if boundary_at.date() != trade_date:
                raise ValueError("freeze close boundary must match trade date")
            existing = self._closed.get(strategy)
            if existing is not None and existing[0] == trade_date:
                return existing[1] == boundary_at
            if existing is not None and existing[0] > trade_date:
                return False
            self._closed[strategy] = (trade_date, boundary_at)
            return True

    def discard_closed_current(self, strategy: Strategy, trade_date: date) -> bool:
        with self._lock:
            if not self.is_closed(strategy, trade_date) or self.is_sealed(strategy, trade_date):
                return False
            formal = self._formal.get(strategy)
            if formal is not None and formal.trade_date == trade_date:
                return False
            current = self._current.get(strategy)
            if strategy in self._head_gaps:
                return False
            if current is not None and current.trade_date == trade_date:
                self._current.pop(strategy, None)
                self._overlays.pop(strategy, None)
            return True

    def seal_for_freeze(
        self,
        strategy: Strategy,
        *,
        boundary_at: datetime,
    ) -> UnifiedFreezeSealResult:
        with self._lock:
            current = self._current.get(strategy)
            if isinstance(current, ScoredFreeze) and IsPreviewFreeze(current):
                return UnifiedFreezeSealResult(False, "preview_only")
            existing = self._seals.get(strategy)
            if existing is not None:
                if existing.source != "current":
                    return UnifiedFreezeSealResult(False, "no_eligible_freeze")
                if existing.boundary_at == boundary_at:
                    return UnifiedFreezeSealResult(
                        True,
                        "already_sealed",
                        existing.freeze,
                        existing.source,
                    )
                return UnifiedFreezeSealResult(False, "different_boundary")
            current = self._current.get(strategy)
            if strategy in self._head_gaps:
                return UnifiedFreezeSealResult(False, "scored_head_retained")
            if (
                isinstance(current, ScoredFreeze)
                and current.trade_date == boundary_at.date()
                and current.observed_at <= boundary_at
                and (current.model_use is None or current.model_use.generated_at <= boundary_at)
            ):
                return self._seal(current, boundary_at, "current")
            return UnifiedFreezeSealResult(False, "no_eligible_freeze")

    def seal_close_fallback(
        self,
        freeze: ScoredFreeze,
        *,
        boundary_at: datetime,
        official_close_version: str,
    ) -> UnifiedFreezeSealResult:
        if not isinstance(freeze, ScoredFreeze):
            raise ValueError("historical snapshots are read-only")
        if IsPreviewFreeze(freeze):
            return UnifiedFreezeSealResult(False, "preview_only")
        with self._lock:
            existing = self._seals.get(freeze.strategy)
            if existing is not None:
                if (
                    existing.source == "explicit"
                    and existing.source_version == freeze.version
                    and existing.boundary_at == boundary_at
                    and ("official_close", official_close_version) in existing.freeze.input_versions
                ):
                    return UnifiedFreezeSealResult(
                        True,
                        "already_sealed",
                        existing.freeze,
                        existing.source,
                    )
                return UnifiedFreezeSealResult(False, "scheduled_freeze_pending")
            if freeze.strategy in self._head_gaps:
                return UnifiedFreezeSealResult(False, "scored_head_retained")
            reasons = ["close_fallback", "official_close"]
            if freeze.stage == "local":
                reasons.append("local_only")
            return self._seal(
                freeze,
                boundary_at,
                "explicit",
                degraded_reasons=tuple(reasons),
                input_versions=(("official_close", official_close_version),),
            )

    def commit_formal(self, record: CommittedFreezeRecord) -> bool:
        if not isinstance(record, CommittedFreezeRecord):
            raise ValueError("historical records are read-only")
        if IsPreviewFreeze(record.freeze):
            return False
        with self._lock:
            existing = self._formal.get(record.strategy)
            if existing is not None:
                return existing.version == record.version and existing.payload_hash == record.payload_hash
            seal = self._seals.get(record.strategy)
            if seal is None or seal.freeze.version != record.freeze.version:
                return False
            self._set_current(record.freeze)
            self._overlays.pop(record.strategy, None)
            self._head_gaps.pop(record.strategy, None)
            self._formal[record.strategy] = record
            self._closed[record.strategy] = (record.trade_date, record.committed_at)
            return True

    def restore_formal(self, record: CommittedFreezeRecord) -> bool:
        if not isinstance(record, CommittedFreezeRecord):
            raise ValueError("historical records are read-only")
        if IsPreviewFreeze(record.freeze):
            return False
        with self._lock:
            current = self._current.get(record.strategy)
            if current is not None and current.trade_date > record.trade_date:
                return False
            existing = self._formal.get(record.strategy)
            if (
                existing is not None
                and existing.trade_date == record.trade_date
                and (existing.version != record.version or existing.payload_hash != record.payload_hash)
            ):
                return False
            self._set_current(record.freeze)
            self._overlays.pop(record.strategy, None)
            self._head_gaps.pop(record.strategy, None)
            self._formal[record.strategy] = record
            self._seals[record.strategy] = _UnifiedFreezeSeal(
                record.committed_at,
                record.freeze.version,
                record.freeze,
                "explicit" if record.commit_kind == "close_fallback" else "current",
            )
            self._closed[record.strategy] = (record.trade_date, record.committed_at)
            return True

    def _seal(
        self,
        freeze: ScoredFreeze,
        boundary_at: datetime,
        source: Literal["current", "explicit"],
        *,
        degraded_reasons: tuple[str, ...] = (),
        input_versions: tuple[tuple[str, str], ...] = (),
    ) -> UnifiedFreezeSealResult:
        rejection = self._adoption_rejection(freeze)
        if rejection is not None:
            return UnifiedFreezeSealResult(False, rejection)
        formal = FormalScoredFreeze(
            freeze,
            degraded_reasons=degraded_reasons,
            input_versions=input_versions,
        )
        self._seals[freeze.strategy] = _UnifiedFreezeSeal(
            boundary_at,
            freeze.version,
            formal,
            source,
        )
        return UnifiedFreezeSealResult(True, "sealed", formal, source)


def _scored_pair_events(
    freezes: tuple[ScoredFreeze, ...],
    overlays: tuple[FreezeOverlay, ...],
) -> tuple[FreezeCommitted, ...]:
    return tuple(
        BuildFreezeCommitted(freeze, initial_overlay_version=overlay.version)
        for freeze, overlay in zip(freezes, overlays, strict=True)
    )


def _identity_rejection(
    current: FreezeIdentity | None,
    candidate: FreezeIdentity,
    expected_version: str | None,
) -> str | None:
    actual_version = current.version if current is not None else None
    if actual_version != expected_version:
        return "cas_mismatch"
    if current is None:
        return _hybrid_parent_rejection(None, candidate)
    if candidate.trade_date < current.trade_date:
        return "stale_trade_date"
    if candidate.trade_date == current.trade_date:
        if isinstance(current, ScoredFreeze) and isinstance(candidate, ScoredFreeze):
            order = dict(current.input_versions).get("astra_order")
            if order is not None and order != dict(candidate.input_versions).get("astra_order"):
                return "locked_seats"
        if candidate.sequence < current.sequence:
            return "stale_sequence"
        if candidate.sequence == current.sequence and candidate != current:
            return "sequence_conflict"
    return _hybrid_parent_rejection(current, candidate)


def _hybrid_parent_rejection(
    current: FreezeIdentity | None,
    candidate: FreezeIdentity,
) -> str | None:
    if not isinstance(candidate, ScoredFreeze) or candidate.stage != "hybrid":
        return None
    if (
        not isinstance(current, ScoredFreeze)
        or current.stage != "local"
        or current.strategy is not candidate.strategy
        or current.trade_date != candidate.trade_date
        or candidate.parent_version != current.version
    ):
        return "parent_mismatch"
    return None


def _scored_rejection(check: _ScoredPublishCheck) -> str | None:
    if check.seal is not None and check.seal.freeze.trade_date == check.freeze.trade_date:
        return "freeze_sealed"
    if check.closed is not None and check.closed[0] == check.freeze.trade_date:
        return "freeze_closed"
    return _identity_rejection(check.current, check.freeze, check.expected_version) or _initial_overlay_rejection(
        check.freeze, check.overlay
    )


def _overlay_rejection(
    current: FreezeIdentity | None,
    existing: FreezeOverlay | None,
    candidate: FreezeOverlay,
    expected_version: str | None,
) -> str | None:
    rejection: str | None = None
    if current is None or current.version != candidate.parent_version:
        rejection = "parent_mismatch"
    elif current.trade_date != candidate.trade_date:
        rejection = "trade_date_mismatch"
    elif candidate.observed_at < current.observed_at:
        rejection = "stale_overlay"
    elif any(
        quote.code
        not in IdentityCodes(current)
        | (DisplayQuoteCodes(current) if isinstance(current, ScoredFreeze) else frozenset())
        for quote in candidate.quotes
    ):
        rejection = "quote_scope_mismatch"
    elif (existing.version if existing is not None else None) != expected_version:
        rejection = "overlay_cas_mismatch"
    elif existing is not None and (
        candidate.observed_at < existing.observed_at or candidate.sequence < existing.sequence
    ):
        rejection = "stale_overlay"
    elif existing is not None and candidate.sequence == existing.sequence and candidate != existing:
        rejection = "overlay_conflict"
    return rejection


def _initial_overlay_rejection(freeze: ScoredFreeze, candidate: FreezeOverlay) -> str | None:
    rejection: str | None = None
    if candidate.strategy is not freeze.strategy or candidate.parent_version != freeze.version:
        rejection = "parent_mismatch"
    elif candidate.trade_date != freeze.trade_date:
        rejection = "trade_date_mismatch"
    elif candidate.observed_at < freeze.observed_at:
        rejection = "stale_overlay"
    else:
        anchors = tuple(item.quote for item in freeze.items if item.selected)
        complete_anchors = tuple(anchor for anchor in anchors if anchor is not None)
        if len(complete_anchors) != len(anchors):
            rejection = "quote_anchor_missing"
        elif frozenset(quote.code for quote in candidate.quotes) != IdentityCodes(freeze):
            rejection = "quote_scope_mismatch"
        elif candidate.quotes != tuple(sorted(complete_anchors, key=lambda quote: quote.code)):
            rejection = "quote_identity_mismatch"
    return rejection


__all__ = [
    "UnifiedFreezeIndex",
    "UnifiedFreezePublishResult",
    "UnifiedPairedPublishResult",
    "UnifiedProfilePair",
    "UnifiedProfiledPublishResult",
    "UnifiedFreezeSealResult",
    "UnifiedFreezeSnapshot",
    "UnifiedOverlayPublishResult",
]
