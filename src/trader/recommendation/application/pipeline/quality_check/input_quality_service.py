"""Classify native scored input before an empty freeze can be published."""

from __future__ import annotations

import math
from collections import Counter
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import datetime
from types import MappingProxyType
from typing import Literal

from trader.recommendation.application.pipeline.dynamic_market.market_snapshot_service import DynamicSourceHealth
from trader.recommendation.application.pipeline.stage_output import (
    MeasuredOutput,
    PipelineStageOutput,
    RequirePreviousStage,
    StageOutput,
)
from trader.recommendation.application.ports.scoring import ScoredNativeInput
from trader.recommendation.domain.candidate.filters import (
    ApplyFilters,
    BoardForSnapshot,
    FilterSeverity,
    HardFilterPolicy,
    LevelOneFilterRules,
)
from trader.recommendation.domain.evidence.pipeline import PipelineStage, Severity, StageReasonAggregate
from trader.recommendation.domain.market.models import Board, FeatureSnapshot
from trader.recommendation.domain.publication.models import (
    ScoredDisposition,
    ScoredSelectionResult,
    ScoredStockEvaluation,
)
from trader.recommendation.domain.selection.scored_selection import (
    STRATEGY_HISTORY_FAILURES,
    ScoredCandidatePlan,
    ScoredCandidateStageCounts,
    SelectedCandidateInput,
)

ScoredInputQualityStatus = Literal[
    "ready",
    "business_empty",
    "transient_invalid_empty",
    "not_ready",
]


@dataclass(frozen=True)
class QualityScoringBatch:
    """Quality records plus immutable population, identity and deferred-input audit context."""

    output: PipelineStageOutput[FeatureSnapshot]
    native_input: ScoredNativeInput

    def __post_init__(self) -> None:
        RequirePreviousStage(self.output, PipelineStage.MODEL_FILTER)
        # Native inputs already require unique stock codes. Preserve full-value
        # equality without comparing every record against the entire population.
        candidates = {item.quote.code: item for item in self.native_input.candidate_features}
        if any(candidates.get(item.quote.code) != item for item in self.output.records):
            raise ValueError("quality scoring records must belong to the native candidate batch")


def PrepareNativeQualityBatch(
    native_input: ScoredNativeInput,
    hard_filter: HardFilterPolicy,
    minimum_history_sessions: int,
    monotonic: Callable[[], float],
) -> QualityScoringBatch:
    """Assess an explicit native/replay candidate batch through the production quality owner."""
    started = monotonic()
    by_code = {item.quote.code: item for item in native_input.candidate_features}
    candidates = StageOutput(
        PipelineStage.MARKET_FEATURES,
        tuple(SelectedCandidateInput(code, by_code.get(code)) for code in native_input.requested_codes),
        input_batch_id=native_input.input_version,
        as_of=native_input.evaluated_at,
        input_count=len(native_input.requested_codes),
        source_health=DynamicSourceHealth(
            native_input.candidate_features, native_input.evaluated_at, sessions=hard_filter.quote_sessions,
        ),
        latency_ms=0,
    )
    quality = MeasuredOutput(
        AssessCandidateInputStage(
            candidates,
            as_of=native_input.evaluated_at,
            minimum_history_sessions=minimum_history_sessions,
            latency_ms=0,
            hard_filter=hard_filter,
        ),
        started,
        monotonic,
    )
    return QualityScoringBatch(quality, native_input)


_TRANSIENT_FILTER_REASONS = frozenset(
    {
        "future_quote",
        "invalid_amount",
        "invalid_cross_source_deviation",
        "invalid_pct_change",
        "invalid_price",
        "invalid_quote_structure",
        "invalid_quote_time",
        "stale_quote",
        "missing_liquidity_history",
        "invalid_liquidity_history",
    }
)
_TRANSIENT_SELECTION_REASONS = STRATEGY_HISTORY_FAILURES | {"production_model_features_missing"}
_SECURITY_IDENTITY_RESTRICTIONS = frozenset(
    {
        "board_identity_degraded",
        "missing_listing_date",
        "missing_listing_age_sessions",
    }
)


@dataclass(frozen=True)
class ScoredInputQuality:
    status: ScoredInputQualityStatus
    population_count: int
    candidate_count: int
    candidate_feature_count: int
    population_rejected_count: int
    candidate_rejected_count: int
    candidate_scored_count: int
    security_master_covered_count: int
    strategy_history_total: int
    history_covered_count: int
    history_required_sessions: int
    candidate_feature_coverage_ratio: float
    security_master_coverage_ratio: float
    history_coverage_ratio: float
    qualification_reason_counts: Mapping[str, int]
    population_filter_reason_counts: Mapping[str, int] = field(default_factory=dict)
    candidate_filter_reason_counts: Mapping[str, int] = field(default_factory=dict)
    candidate_transient_reason_counts: Mapping[str, int] = field(default_factory=dict)
    candidate_optional_reason_counts: Mapping[str, int] = field(default_factory=dict)
    degraded_reasons: tuple[str, ...] = ()
    data_pending_count: int = 0
    refresh_pending_count: int = 0

    def __post_init__(self) -> None:
        for value in (
            self.population_count,
            self.candidate_count,
            self.candidate_feature_count,
            self.population_rejected_count,
            self.candidate_rejected_count,
            self.candidate_scored_count,
            self.security_master_covered_count,
            self.history_covered_count,
            self.data_pending_count,
            self.refresh_pending_count,
        ):
            if value < 0:
                raise ValueError("scored input quality counts cannot be negative")
        _validate_history_requirement(self.history_required_sessions)
        if self.population_rejected_count > self.population_count:
            raise ValueError("scored rejected population cannot exceed population")
        if max(self.candidate_rejected_count, self.candidate_scored_count) > self.candidate_count:
            raise ValueError("scored candidate quality counts cannot exceed candidates")
        if max(self.candidate_feature_count, self.security_master_covered_count) > self.candidate_count:
            raise ValueError("scored candidate coverage counts cannot exceed candidates")
        if not self.history_covered_count <= self.strategy_history_total <= self.population_count:
            raise ValueError("strategy history coverage must belong to the assessed population")
        for ratio in (
            self.candidate_feature_coverage_ratio,
            self.security_master_coverage_ratio,
            self.history_coverage_ratio,
        ):
            if not math.isfinite(ratio) or not 0.0 <= ratio <= 1.0:
                raise ValueError("scored candidate coverage ratios must be in [0, 1]")
        object.__setattr__(
            self, "qualification_reason_counts", _validated_reason_counts(self.qualification_reason_counts)
        )
        object.__setattr__(
            self, "population_filter_reason_counts", _validated_reason_counts(self.population_filter_reason_counts)
        )
        object.__setattr__(
            self, "candidate_filter_reason_counts", _validated_reason_counts(self.candidate_filter_reason_counts)
        )
        object.__setattr__(
            self, "candidate_transient_reason_counts", _validated_reason_counts(self.candidate_transient_reason_counts)
        )
        object.__setattr__(
            self, "candidate_optional_reason_counts", _validated_reason_counts(self.candidate_optional_reason_counts)
        )
        object.__setattr__(self, "degraded_reasons", tuple(sorted(set(self.degraded_reasons))))

    @property
    def publishable(self) -> bool:
        return self.status in {"ready", "business_empty"}


@dataclass(frozen=True)
class ScoredInputQualityOptions:
    minimum_history_sessions: int = 20
    industry_model_missing_codes: frozenset[str] = frozenset()
    candidate_stage_counts: ScoredCandidateStageCounts | None = None
    preselection_transient_invalid: bool = False


def AssessScoredInputQuality(
    native_input: ScoredNativeInput,
    selection: ScoredSelectionResult,
    options: ScoredInputQualityOptions | None = None,
) -> ScoredInputQuality:
    options = options or ScoredInputQualityOptions()
    minimum_history_sessions = options.minimum_history_sessions
    candidate_stage_counts = options.candidate_stage_counts
    preselection_transient_invalid = options.preselection_transient_invalid
    if minimum_history_sessions < 1:
        raise ValueError("scored input minimum history sessions must be positive")
    requested_codes = set(native_input.requested_codes)
    candidate_codes = {feature.quote.code for feature in native_input.candidate_features}
    evaluations = {item.code: item for item in selection.evaluations}
    candidate_evaluations = tuple(evaluations[code] for code in sorted(candidate_codes) if code in evaluations)
    if len(candidate_evaluations) != len(candidate_codes):
        raise ValueError("scored input quality requires every explicit candidate evaluation")
    candidate_filter_counts: Counter[str] = Counter(
        reason.code for item in candidate_evaluations for reason in item.filter_reasons
    )
    optional_counts: Counter[str] = Counter(
        code
        for item in candidate_evaluations
        for code in {
            *(reason.code for reason in item.optional_flags),
            *item.features.quote.execution_restrictions,
        }
    )
    transient_counts: Counter[str] = Counter(
        reason.code
        for item in candidate_evaluations
        if item.disposition is not ScoredDisposition.REJECT
        for reason in item.filter_reasons
        if reason.code in _TRANSIENT_FILTER_REASONS
    )
    transient_counts.update(
        item.selection_skip_reason
        for item in candidate_evaluations
        if item.selection_skip_reason in _TRANSIENT_SELECTION_REASONS
    )
    candidate_scored_count = sum(item.local_score is not None for item in candidate_evaluations)
    evaluated_features = {code: item.features for code, item in evaluations.items() if code in candidate_codes}
    security_master_covered_count = sum(
        _security_master_complete(evaluated_features.get(code)) for code in requested_codes
    )
    # Discovery can use the base window at close. Keep only its final exclusions
    # and count directed requests once, after the refreshed dynamic filters.
    directed = selection.stage_counts
    if directed is None:
        raise ValueError("scored input quality requires qualification counts")
    failures = {
        code: reason
        for code, reason in (candidate_stage_counts.qualification_failures if candidate_stage_counts else ())
        if code not in requested_codes
    }
    history_total = directed.dynamic_filter_eligible + len(failures)
    failures.update(directed.qualification_failures)
    history_covered_count = history_total - sum(reason in STRATEGY_HISTORY_FAILURES for reason in failures.values())
    requested_count = len(requested_codes)
    candidate_feature_coverage_ratio = _coverage_ratio(len(candidate_codes), requested_count)
    security_master_coverage_ratio = _coverage_ratio(security_master_covered_count, requested_count)
    history_coverage_ratio = _coverage_ratio(history_covered_count, history_total)
    blocking_coverage_reasons = tuple(
        reason
        for failed, reason in (
            (
                requested_count > 0 and candidate_feature_coverage_ratio < 1.0,
                "candidate_feature_coverage_incomplete",
            ),
            (
                requested_count > 0 and security_master_coverage_ratio < 1.0,
                "security_master_coverage_incomplete",
            ),
        )
        if failed
    )
    history_reasons = ("strategy_history_coverage_partial",) if history_covered_count < history_total else ()
    if not requested_codes:
        status: ScoredInputQualityStatus = (
            "transient_invalid_empty" if preselection_transient_invalid else "business_empty"
        )
    elif blocking_coverage_reasons:
        status = "not_ready"
    elif candidate_scored_count:
        status = "ready"
    elif transient_counts:
        status = "transient_invalid_empty"
    else:
        status = "business_empty"
    population_filter_counts = dict(selection.population_filter_reason_counts)
    data_pending_count = sum(
        bool(
            _TRANSIENT_FILTER_REASONS.intersection(reason.code for reason in item.filter_reasons)
            - {"stale_quote", "future_quote"}
        )
        for item in selection.evaluations
        if item.disposition is not ScoredDisposition.REJECT
        and not {"stale_quote", "future_quote"}.intersection(reason.code for reason in item.filter_reasons)
    )
    refresh_pending_count = sum(
        bool({"stale_quote", "future_quote"}.intersection(reason.code for reason in item.filter_reasons))
        for item in selection.evaluations
        if item.disposition is not ScoredDisposition.REJECT
    )
    return ScoredInputQuality(
        status=status,
        population_count=len(native_input.market_features),
        candidate_count=requested_count,
        candidate_feature_count=len(candidate_codes),
        population_rejected_count=selection.population_rejected_count,
        candidate_rejected_count=sum(item.disposition is ScoredDisposition.REJECT for item in candidate_evaluations),
        candidate_scored_count=candidate_scored_count,
        security_master_covered_count=security_master_covered_count,
        strategy_history_total=history_total,
        history_covered_count=history_covered_count,
        qualification_reason_counts=Counter(
            "industry_model_unavailable"
            if reason == "production_model_features_missing" and code in options.industry_model_missing_codes
            else reason
            for code, reason in failures.items()
        ),
        history_required_sessions=minimum_history_sessions,
        candidate_feature_coverage_ratio=candidate_feature_coverage_ratio,
        security_master_coverage_ratio=security_master_coverage_ratio,
        history_coverage_ratio=history_coverage_ratio,
        population_filter_reason_counts=population_filter_counts,
        candidate_filter_reason_counts=candidate_filter_counts,
        candidate_transient_reason_counts=transient_counts,
        candidate_optional_reason_counts=optional_counts,
        degraded_reasons=(*tuple(optional_counts), *blocking_coverage_reasons, *history_reasons),
        data_pending_count=data_pending_count,
        refresh_pending_count=refresh_pending_count,
    )


def HasTransientCandidateGap(plan: ScoredCandidatePlan) -> bool:
    return any(HasTransientEvaluationGap(item) for item in plan.evaluations)


def HasTransientEvaluationGap(evaluation: ScoredStockEvaluation) -> bool:
    return bool(
        (
            evaluation.disposition is not ScoredDisposition.REJECT
            and _TRANSIENT_FILTER_REASONS.intersection(reason.code for reason in evaluation.filter_reasons)
        )
        or evaluation.selection_skip_reason in _TRANSIENT_SELECTION_REASONS
    )


def _coverage_ratio(covered: int, total: int) -> float:
    return round(covered / total, 6) if total else 0.0


def _validated_reason_counts(values: Mapping[str, int]) -> Mapping[str, int]:
    counts = dict(values)
    if any(not key or value < 0 for key, value in counts.items()):
        raise ValueError("scored input quality reason counts must be non-negative")
    return MappingProxyType(dict(sorted(counts.items())))


def _validate_history_requirement(value: int) -> None:
    if value < 1:
        raise ValueError("scored input quality history requirement must be positive")


def _security_master_complete(feature: FeatureSnapshot | None) -> bool:
    if feature is None:
        return False
    quote = feature.quote
    return BoardForSnapshot(feature) is not Board.UNSUPPORTED and not _SECURITY_IDENTITY_RESTRICTIONS.intersection(
        quote.execution_restrictions
    )


def _history_complete(feature: FeatureSnapshot | None, *, minimum_history_sessions: int) -> bool:
    if feature is None or feature.history_days < minimum_history_sessions:
        return False
    amount_median = feature.optional_value("amount_median_20d")
    return amount_median is not None and math.isfinite(amount_median) and amount_median > 0.0


def AssessCandidateInputStage(
    source: PipelineStageOutput[SelectedCandidateInput],
    *,
    as_of: datetime,
    minimum_history_sessions: int,
    latency_ms: int,
    hard_filter: HardFilterPolicy,
) -> PipelineStageOutput[FeatureSnapshot]:
    """Assess the actual directed input for the selected reserve, including missing quotes."""
    if source.snapshot.stage is not PipelineStage.MARKET_FEATURES:
        raise ValueError("quality assessment requires the current feature preparation batch")
    validation_rules = tuple(
        rule
        for rule in LevelOneFilterRules(max_age_seconds=30.0, policy=hard_filter)
        if rule.severity is FilterSeverity.DEFERRED
    )
    accepted: list[FeatureSnapshot] = []
    pending: Counter[str] = Counter()
    for selected in source.records:
        feature = selected.features
        invalid = ApplyFilters(feature, validation_rules, now=as_of).deferred if feature is not None else ()
        if feature is None:
            pending["candidate_quotes_pending"] += 1
        elif invalid:
            reasons = tuple(reason.code for reason in invalid)
            pending[next((reason for reason in reasons if reason in {"stale_quote", "future_quote"}), reasons[0])] += 1
        elif not _history_complete(feature, minimum_history_sessions=minimum_history_sessions):
            pending["strategy_history_insufficient"] += 1
        elif not _security_master_complete(feature):
            pending["security_master_coverage_incomplete"] += 1
        else:
            accepted.append(feature)
    aggregates = tuple(
        StageReasonAggregate(code, code.replace("_", " "), count, Severity.WARNING)
        for code, count in sorted(pending.items())
    )
    health = (
        DynamicSourceHealth(
            tuple(item.features for item in source.records if item.features is not None), as_of,
            sessions=hard_filter.quote_sessions,
        )
        if source.records
        else source.snapshot.source_health
    )
    output = StageOutput(
        PipelineStage.MARKET_FEATURES,
        accepted,
        input_batch_id=source.snapshot.input_batch_id,
        as_of=as_of,
        input_count=source.snapshot.input_count,
        pending_count=source.snapshot.pending_count + sum(pending.values()),
        reasons=tuple(
            StageReasonAggregate(code, code.replace("_", " "), count, Severity.WARNING)
            for code, count in sorted(
                (
                    Counter({item.code: item.count for item in source.snapshot.reasons})
                    + Counter({item.code: item.count for item in aggregates})
                ).items()
            )
        ),
        source_health=health,
        latency_ms=latency_ms,
    )
    return output


__all__ = [
    "ScoredInputQuality",
    "ScoredInputQualityStatus",
    "AssessCandidateInputStage",
    "AssessScoredInputQuality",
    "HasTransientCandidateGap",
]
