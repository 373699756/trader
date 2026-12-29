"""Build the immutable stage-5 dynamic collection result."""

from __future__ import annotations

from collections import Counter
from datetime import datetime
from zoneinfo import ZoneInfo

from trader.recommendation.application.pipeline.stage_output import (
    PipelineStageOutput,
    RequirePreviousStage,
    StageOutput,
)
from trader.recommendation.domain.evidence.pipeline import (
    PipelineStage,
    Severity,
    SourceHealth,
    SourceHealthState,
    StageReasonAggregate,
)
from trader.recommendation.domain.market.eligibility import IssuerEligibilityFreeze, IssuerEligibilityReason
from trader.recommendation.domain.market.models import FeatureSnapshot
from trader.recommendation.domain.market.quote_freshness import (
    DEFAULT_QUOTE_SESSION_TIMES,
    QuoteFreshnessAgeSeconds,
    QuoteSessionTimes,
)
from trader.recommendation.domain.market.static import StaticIssuer


def BuildDynamicMarketSnapshot(
    source: PipelineStageOutput[StaticIssuer],
    loaded: tuple[FeatureSnapshot, ...],
    *,
    as_of: datetime,
    data_version: str,
    latency_ms: int,
    exclusions: tuple[IssuerEligibilityFreeze, ...] = (),
    quote_sessions: QuoteSessionTimes = DEFAULT_QUOTE_SESSION_TIMES,
    failed_sources: frozenset[str] = frozenset(),
    used_fallback: bool = False,
) -> PipelineStageOutput[FeatureSnapshot]:
    RequirePreviousStage(source, PipelineStage.DYNAMIC_MARKET)
    requested = {item.code for item in source.records}
    loaded_codes = tuple(item.quote.code for item in loaded)
    if len(loaded_codes) != len(set(loaded_codes)) or not set(loaded_codes) <= requested:
        raise ValueError("dynamic market output must be a unique subset of eligible issuers")
    rejected = {
        item.code: item.reason for item in exclusions
        if item.code in requested and item.code not in loaded_codes
        and item.reason in (IssuerEligibilityReason.HISTORICAL_ST, IssuerEligibilityReason.HISTORICAL_DELISTING_WARNING)
    }
    pending = len(requested) - len(loaded_codes) - len(rejected)
    reasons: tuple[StageReasonAggregate, ...] = (
        (StageReasonAggregate("refresh_pending", "refresh pending", pending, Severity.WARNING),) if pending else ()
    )
    reasons += tuple(
        StageReasonAggregate(reason.value, reason.value.replace("_", " "), count, Severity.WARNING)
        for reason, count in sorted(Counter(rejected.values()).items())
        if reason is not None
    )
    return StageOutput(
        PipelineStage.DYNAMIC_MARKET,
        loaded,
        input_batch_id=source.snapshot.output_batch_id,
        as_of=as_of,
        input_count=len(source.records),
        rejected_count=len(rejected),
        pending_count=pending,
        reasons=reasons,
        source_health=DynamicSourceHealth(
            loaded, as_of, sessions=quote_sessions, failed_sources=failed_sources, used_fallback=used_fallback,
        ),
        latency_ms=latency_ms,
        output_batch_id=f"{source.snapshot.output_batch_id}:dynamic_market:{data_version}:{as_of:%Y%m%dT%H%M%S%f}",
    )


def DynamicSourceHealth(
    features: tuple[FeatureSnapshot, ...], as_of: datetime, *, sessions: QuoteSessionTimes = DEFAULT_QUOTE_SESSION_TIMES,
    failed_sources: frozenset[str] = frozenset(),
    used_fallback: bool = False,
) -> SourceHealth:
    """Count a failed route even if a retained row still names that provider."""
    sources = {feature.quote.source for feature in features if feature.quote.source} | failed_sources
    invalid = {
        feature.quote.source
        for feature in features
        if feature.quote.source
        and QuoteFreshnessAgeSeconds(
            feature.quote.source_time, as_of, preview_context=feature.preview_context, sessions=sessions,
        ) > 30.0
    }
    healthy = {
        feature.quote.source
        for feature in features
        if feature.quote.source
        and QuoteFreshnessAgeSeconds(
            feature.quote.source_time, as_of, preview_context=feature.preview_context, sessions=sessions,
        ) <= 30.0
    } - invalid - failed_sources
    state = (
        SourceHealthState.READY
        if sources and sources == healthy and not used_fallback
        else (SourceHealthState.DEGRADED if healthy else SourceHealthState.UNAVAILABLE)
    )
    latest = max(
        (
            feature.quote.received_time.astimezone(ZoneInfo("Asia/Shanghai"))
            for feature in features
            if feature.quote.received_time <= as_of and feature.quote.source not in failed_sources
        ),
        default=None,
    )
    age = max((feature.quote.age_seconds(as_of) for feature in features), default=None)
    return SourceHealth(state, len(sources), len(healthy), latest, age)


__all__ = ["BuildDynamicMarketSnapshot", "DynamicSourceHealth"]
