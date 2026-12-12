"""DeepSeek upgrade and freeze adapters for the unified scheduler."""

from __future__ import annotations

import time
from collections.abc import Callable
from datetime import date, datetime
from typing import Literal

from trader.recommendation.application.pipeline.freeze_publish.freeze_coordinator import ScoredFreezeCoordinator
from trader.recommendation.application.pipeline.local_score.local_freeze_builder import LocalFreezeBuilder
from trader.recommendation.application.pipeline.policy import RecommendationPolicy
from trader.recommendation.application.pipeline.risk_review.deepseek_evidence_gate import NormalizeScoredReviewTimes
from trader.recommendation.application.pipeline.score_merge.score_fusion import ScoreFusionPort, ScoreFusionService
from trader.recommendation.application.ports.deepseek import DeepSeekReviewUnavailableError, TomorrowDeepSeekReviewPort
from trader.recommendation.application.ports.runtime import (
    CycleRequest,
    DeepSeekUpgradePort,
    FreezePort,
    ReviewUnavailableError,
    SealUnavailableError,
    SharedDeepSeekRuntimeContract,
)
from trader.recommendation.domain.evidence.review import DeepSeekReview, ReviewOutcome
from trader.recommendation.domain.publication.freeze_identity import (
    FreezeIdentity,
    IsShadowFreeze,
    ScoredFreeze,
)
from trader.recommendation.domain.publication.models import Strategy


class DeepSeekAdapter(DeepSeekUpgradePort):
    def __init__(
        self,
        reviewer: TomorrowDeepSeekReviewPort,
        policy: RecommendationPolicy,
        freeze_builder: LocalFreezeBuilder,
        fusion: ScoreFusionPort | None = None,
        *,
        monotonic: Callable[[], float] = time.monotonic,
        now: Callable[[], datetime],
    ) -> None:
        self._reviewer = reviewer
        self._policy = policy
        self._freeze_builder = freeze_builder
        self._fusion = fusion if fusion is not None else ScoreFusionService(monotonic=monotonic)
        self._monotonic = monotonic
        self._now = now

    @property
    def runtime_contract(self) -> SharedDeepSeekRuntimeContract:
        return SharedDeepSeekRuntimeContract(168, True, True)

    def build_hybrid(self, local: ScoredFreeze, request: CycleRequest) -> ScoredFreeze | None:
        if IsShadowFreeze(local):
            return None
        projection = self._freeze_builder.projection(local.version)
        if projection is None:
            return None
        candidates = projection.review_candidates
        if not candidates:
            return None
        deadline = request.review_deadline
        started = self._monotonic()
        failure_reason = "deepseek_review_unavailable"
        try:
            reviews = self._reviewer.review(
                request.strategy,
                tuple(candidate.features for candidate in candidates),
                phase=request.phase,
                deadline=deadline,
                contexts={candidate.code: candidate.context for candidate in candidates},
            )
            failure_reason = "deepseek_manifest_validation_failed"
            expected = {
                candidate.code: self._reviewer.evidence_manifest_hash(candidate.features) for candidate in candidates
            }
            manifests_match = self._fusion.manifests_match(projection, reviews, expected)
            invalid_reason = (
                "deepseek_manifest_mismatch"
                if not manifests_match
                else "deepseek_review_time_invalid"
                if NormalizeScoredReviewTimes(reviews, deadline) is None
                else None
            )
        except (DeepSeekReviewUnavailableError, OSError, RuntimeError, TypeError, ValueError) as exc:
            failed_at = self._now()
            failed = {
                candidate.code: DeepSeekReview(
                    candidate.code, ReviewOutcome.REJECTED, {}, (), failed_at, error=failure_reason
                )
                for candidate in candidates
            }
            observed = self._fusion.fuse(
                projection,
                self._policy,
                failed,
                review_deadline=deadline,
                review_latency_ms=max(0, int((self._monotonic() - started) * 1000)),
            )
            if observed is not None:
                self._freeze_builder.register_review(projection, observed)
            raise ReviewUnavailableError(type(exc).__name__) from exc
        if invalid_reason is not None:
            failed_at = self._now()
            reviews = {
                candidate.code: DeepSeekReview(
                    candidate.code, ReviewOutcome.REJECTED, {}, (), failed_at, error=invalid_reason
                )
                for candidate in candidates
            }
        hybrid = self._fusion.fuse(
            projection,
            self._policy,
            reviews,
            review_deadline=deadline,
            review_latency_ms=max(0, int((self._monotonic() - started) * 1000)),
        )
        if hybrid is not None:
            return self._freeze_builder.register_review(projection, hybrid)
        return None


class FreezeAdapter(FreezePort):
    def __init__(
        self,
        tomorrow: ScoredFreezeCoordinator,
        d25: ScoredFreezeCoordinator,
    ) -> None:
        self._freezers: dict[Strategy, ScoredFreezeCoordinator] = {
            Strategy.TOMORROW: tomorrow,
            Strategy.D25: d25,
        }

    def retry_pending_restores(self, trade_date: date) -> tuple[Strategy, ...]:
        return tuple(strategy for strategy, freezer in self._freezers.items() if freezer.retry_pending_restore(trade_date))

    def freeze(self, strategy: Strategy, at: datetime, current: FreezeIdentity | None) -> bool:
        del at, current
        result = self._freezers[strategy].freeze_scheduled()
        return self._formal_record_available(result.status)

    def freeze_close_fallback(
        self,
        strategy: Strategy,
        at: datetime,
        current: ScoredFreeze,
        *,
        recovery_path: Literal["current", "close_rebuild"],
        official_close_version: str,
    ) -> bool:
        del at
        freezer = self._freezers.get(strategy)
        if freezer is None:
            raise SealUnavailableError("close fallback is only available for tomorrow and d25")
        result = freezer.freeze_close_fallback(
            current,
            recovery_path=recovery_path,
            official_close_version=official_close_version,
        )
        return self._formal_record_available(result.status)

    @staticmethod
    def _formal_record_available(status: str) -> bool:
        if status in {"frozen", "already_frozen"}:
            return True
        if status in {"shadow_only", "preview_only"}:
            return False
        raise SealUnavailableError(status)


__all__ = ["DeepSeekAdapter", "FreezeAdapter"]
