"""Summarize only the inputs that belong to this scored publication."""

from __future__ import annotations

from collections import Counter

from trader.recommendation.application.pipeline.policy import RecommendationPolicy
from trader.recommendation.application.pipeline.quality_check.input_quality_service import ScoredInputQuality
from trader.recommendation.application.ports.scoring import ScoredNativeInput
from trader.recommendation.domain.publication.models import ScoredSelectionResult
from trader.recommendation.domain.scoring.scoring import MissingReliabilityFields
from trader.recommendation.domain.scoring.scoring_calculations import IsValueMissing, ReliabilityFields
from trader.recommendation.domain.selection.scored_selection import MODEL_INPUT_FAILURES, STRATEGY_HISTORY_FAILURES

_RELIABILITY = "board_data_reliability_below_threshold"
_DIRECTED_REASONS = (
    _RELIABILITY, "corporate_risk_window_unavailable", "structured_risk_unavailable",
    "research_data_degraded", "intraday_data_degraded", "market_data_degraded",
)


def SnapshotQualityCounts(
    source: ScoredNativeInput,
    selection: ScoredSelectionResult,
    quality: ScoredInputQuality,
    policy: RecommendationPolicy,
) -> tuple[tuple[str, int], ...]:
    """Keep discovery, directed feature and board denominators distinct from seat counts."""
    counts = Counter(
        candidate_feature_count=quality.candidate_feature_count,
        strategy_history_total=quality.strategy_history_total,
        strategy_history_eligible=quality.history_covered_count,
    )
    for key in _DIRECTED_REASONS:
        counts[key] = quality.candidate_optional_reason_counts.get(key, 0)
    for key in STRATEGY_HISTORY_FAILURES | MODEL_INPUT_FAILURES:
        counts[key] = quality.qualification_reason_counts.get(key, 0)

    fields = {
        board: ReliabilityFields(source.strategy, weights, phase=source.phase)
        for board, weights in policy.board_local_strategy_weights[source.strategy].items()
    }
    directed = {item.quote.code for item in source.candidate_features}
    for item in selection.evaluations:
        feature = item.features
        if item.code not in directed or feature.board_population is None:
            continue
        board = feature.quote.board
        applicable = fields[board]
        counts.setdefault(f"{board.value}_below_threshold", 0)
        counts.setdefault(f"{board.value}_sample_limited", 0)
        if "tail_return_30m" in applicable:
            counts[f"{board.value}_tail_assessed"] += 1
            counts[f"{board.value}_tail_missing"] += int(
                IsValueMissing(feature.values.get("tail_return_30m"))
                or IsValueMissing(feature.values.get("tail_volume_ratio"))
            )
        if not any(flag.code == _RELIABILITY for flag in item.optional_flags):
            continue
        counts[f"{board.value}_below_threshold"] += 1
        if feature.parameter_status in {"insufficient", "stale"}:
            counts[f"{board.value}_sample_limited"] += 1
        for name in MissingReliabilityFields(feature, source.strategy, applicable):
            counts[f"{board.value}_missing_{name}"] += 1
    return tuple(sorted(counts.items()))
