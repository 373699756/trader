"""Explicit serializers for unified freeze HTTP and SSE boundaries."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import asdict
from datetime import datetime

from trader.http_api.response.model_quality import ProjectModelQuality
from trader.recommendation.application.pipeline.freeze_publish.event_stream import (
    FreezeBatchPayload,
    FreezeEventPayload,
    FreezeReplacementPatch,
    OverlayEventPayload,
    ResearchEventPayload,
    ResyncEventPayload,
    UnifiedPublishedEvent,
)
from trader.recommendation.application.pipeline.freeze_publish.read_only_queries import (
    CurrentProjectionVersion,
    FreezeItemView,
    FreezeView,
    OutcomeTierSummary,
    UnifiedFreezeQueries,
)
from trader.recommendation.domain.evidence.pipeline import (
    PipelineFacet,
    PipelineMetricRange,
    PipelineReasonCount,
    PipelineStageSnapshot,
    PipelineStageStatus,
    RecommendationPipelineStatus,
)
from trader.recommendation.domain.market.frozen_performance import FrozenClose
from trader.recommendation.domain.market.research import ResearchComponentCoverage
from trader.recommendation.domain.outcomes.prediction_target import ParsePredictionTargetIdentity, PredictionTarget
from trader.recommendation.domain.publication.freeze_identity import FreezeItem, FreezeQuote
from trader.recommendation.domain.publication.historical_pipeline import (
    HistoricalFacet,
    HistoricalMetricRange,
    HistoricalPipelineAudit,
    HistoricalReasonCount,
    HistoricalStageSnapshot,
    HistoricalStageStatus,
)
from trader.recommendation.domain.publication.model_use import ModelUse
from trader.recommendation.domain.publication.models import ScoredHeadGap, Strategy
from trader.recommendation.domain.publication.preview import PreviewContext
from trader.recommendation.domain.publication.score_ledger import ScoreLedgerPayload


def SerializeOutcomeSummary(item: OutcomeTierSummary) -> dict[str, object]:
    summary: dict[str, object] = {
        "tier": item.tier,
        "horizon": item.horizon,
        "sample_count": item.sample_count,
        "complete_count": item.complete_count,
        "freeze_dates": [day.isoformat() for day in item.freeze_dates],
        "positive_count": item.positive_count,
        "average_net_excess_pct": item.average_net_excess_pct,
    }
    if item.prediction_target is not None:
        summary.update({
            "prediction_target": item.prediction_target,
            "target": _prediction_target(item.prediction_target),
            "settled_dates": [day.isoformat() for day in item.settled_dates],
            "pending_count": item.sample_count - item.complete_count,
            "hit_count": item.hit_count,
            "hit_rate_pct": (
                100 * item.hit_count / item.complete_count if item.hit_count is not None and item.complete_count else None
            ),
            "priced_count": item.priced_count,
            "unpriced_count": item.complete_count - item.priced_count,
            "rise_count": item.rise_count,
            "rise_rate_pct": 100 * item.rise_count / item.priced_count if item.priced_count else None,
            "decline_count": item.decline_count,
            "decline_rate_pct": 100 * item.decline_count / item.priced_count if item.priced_count else None,
            "drop_5_count": item.drop_5_count,
            "drop_5_rate_pct": 100 * item.drop_5_count / item.priced_count if item.priced_count else None,
            "mean_return_pct": item.mean_return_pct,
            "worst_return_pct": item.worst_return_pct,
        })
    return summary


def SerializeFreezeView(view: FreezeView, *, configured_target: PredictionTarget | None = None) -> dict[str, object]:
    if view.strategy is Strategy.LONG:
        return _serialize_long_view(view)
    return {

        **_preview_fields(view.preview_context, view.observed_at),
        "status": view.status,
        "strategy": view.strategy.value,
        "trade_date": view.trade_date.isoformat() if view.trade_date is not None else None,
        "view": view.view,
        "score_status": view.score_status,
        **(
            {"head_availability": {
                **_serialize_head_gap(view.head_gap),
                "status": "retained" if view.freeze_version is not None else "unavailable",
            }}
            if view.head_gap is not None else {}
        ),
        "freeze_version": view.freeze_version,
        "publication_id": view.freeze_version,
        "publication_sequence": view.publication_sequence,
        "projection_version": view.projection_version,
        "content_hash": view.content_hash,
        "observed_at": _time(view.observed_at),
        **_model_use_fields(view.model_use),
        "data_age_seconds": view.data_age_seconds,
        "stage": view.stage,
        "frozen": view.frozen,
        "frozen_at": _time(view.frozen_at),
        "freeze_kind": view.freeze_kind,
        "input_versions": dict(view.input_versions),
        **_prediction_fields(view.strategy, view.input_versions, configured_target if view.freeze_version is None else None),
        "coverage": {
            "candidate_count": view.coverage.candidate_count,
            "evaluated_count": view.coverage.evaluated_count,
            "rejected_count": view.coverage.rejected_count,
            "selected_count": view.coverage.selected_count,
            "executable_count": view.coverage.executable_count,
            "observation_count": view.coverage.observation_count,
            "unavailable_count": view.coverage.unavailable_count,
        },
        "filter_reason_counts": dict(view.filter_reason_counts),
        "quality_counts": dict(view.selection_diagnostics.quality_counts) if view.selection_diagnostics else {},
        "read_reasons": list(view.read_reasons),
        "pipeline": _serialize_pipeline(view.pipeline),
        "selection_diagnostics": (
            {
                "maximum_final_score": view.selection_diagnostics.maximum_final_score,
                "executable_threshold": view.selection_diagnostics.executable_threshold,
                "observation_floor": view.selection_diagnostics.observation_floor,
                "executable_limit": view.selection_diagnostics.executable_limit,
                "observation_limit": view.selection_diagnostics.observation_limit,
                "selected_executable_count": view.selection_diagnostics.selected_executable_count,
                "selected_observation_count": view.selection_diagnostics.selected_observation_count,
                "review_candidate_count": view.selection_diagnostics.review_candidate_count,
                "empty_reason": view.selection_diagnostics.empty_reason,
            }
            if view.selection_diagnostics is not None
            else None
        ),
        "degraded_reasons": list(view.degraded_reasons),
        "items": [SerializeFreezeItem(item) for item in view.items],
        "top_scores": [SerializeFreezeItem(item) for item in view.top_scores],
        "outcome_summaries": [SerializeOutcomeSummary(item) for item in view.outcome_summaries],
        "draft": (
            {
                "freeze_version": view.draft.freeze_version,
                "content_hash": view.draft.content_hash,
                "observed_at": _time(view.draft.observed_at),
                **_model_use_fields(view.draft.model_use),
                "input_versions": dict(view.draft.input_versions),
                "items": [SerializeFreezeItem(item) for item in view.draft.items],
                "top_scores": [SerializeFreezeItem(item) for item in view.draft.top_scores],
            }
            if view.draft is not None
            else None
        ),
    }


def _model_use_fields(model: ModelUse | None) -> dict[str, object]:
    return {
        "model_hash": model.model_hash if model else None,
        "model_quality": ProjectModelQuality(asdict(model.quality)) if model else None,
        "model_adopted_at": _time(model.adopted_at) if model else None,
        **({"generated_at": _time(model.generated_at)} if model else {}),
        "quote_as_of": _time(model.quote_as_of) if model else None,
        "prediction_dates": [day.isoformat() for day in model.prediction_dates] if model else [],
    }


def _serialize_long_view(view: FreezeView) -> dict[str, object]:
    return {

        "status": view.status,
        "strategy": view.strategy.value,
        "trade_date": view.trade_date.isoformat() if view.trade_date is not None else None,
        "view": "current",
        "score_status": "not_applicable",
        "publication_id": view.freeze_version,
        "projection_version": view.projection_version,
        "content_hash": view.content_hash,
        "observed_at": _time(view.observed_at),
        "data_age_seconds": view.data_age_seconds,
        "input_versions": dict(view.input_versions),
        "coverage": {
            "item_count": len(view.items),
            "available_quote_count": view.coverage.evaluated_count,
        },
        "degraded_reasons": list(view.degraded_reasons),
        "items": [_serialize_long_item(item) for item in view.items],
        "read_reasons": list(view.read_reasons),
        "long_groups": [
            {"name": group.name, "category": group.category, "codes": list(group.codes), "count": len(group.codes),
             "source": group.source, "source_section": group.source_section,
             "sections": [{"source_section": section.source_section, "codes": list(section.codes)}
                          for section in group.sections]}
            for group in view.long_groups
        ],
    }


def _serialize_long_item(item: FreezeItemView) -> dict[str, object]:
    review = item.long_review
    return {
        "code": item.code,
        "name": item.name,
        "industry": item.industry,
        "group": item.group,
        "observation_reason": item.action_reason,
        "selection_anchor": {
            "date": item.selection_date.isoformat() if item.selection_date is not None else None,
            "price": item.selection_price,
        },
        "selection_to_now_pct": item.selection_to_now_pct,
        **({"long_review": {
            "status": review.status,
            "tags": list(review.tags),
            "reasons": list(review.reasons),
            "reviewed_on": review.reviewed_on.isoformat(),
            "report_date": review.report_date.isoformat() if review.report_date else None,
            "close_date": review.close_date.isoformat() if review.close_date else None,
            "close_price": review.close_price,
            "pe": review.pe,
            "pb": review.pb,
            "peer_industry": review.peer_industry,
            "peer_count": review.peer_count,
            "peer_pe": review.peer_pe,
            "peer_pb": review.peer_pb,
            "filing_verified_on": review.filing_verified_on.isoformat() if review.filing_verified_on else None,
        }} if review is not None else {}),
        "quote": {
            "price": item.price,
            "pct_change": item.pct_change,
            "amount": item.amount,
            "turnover_rate": item.turnover_rate,
            "market_cap": item.market_cap,
            "source": item.quote_source,
            "source_time": _time(item.quote_time),
            "status": item.quote_status,
        },
    }


def _serialize_pipeline(
    pipeline: RecommendationPipelineStatus | HistoricalPipelineAudit | None,
) -> dict[str, object] | None:
    if pipeline is None:
        return None
    facts = (
        {item.stage.value: item for item in pipeline.stage_snapshots} if pipeline.stages[0].key == "local_data" else {}
    )
    return {
        "current_stage": pipeline.current_stage,
        "elapsed_ms": pipeline.elapsed_ms,
        "stage_snapshots": [_serialize_stage_snapshot(stage) for stage in pipeline.stage_snapshots],
        "stages": [_serialize_pipeline_stage(stage, facts.get(stage.key)) for stage in pipeline.stages],
    }


def _serialize_stage_snapshot(stage: PipelineStageSnapshot | HistoricalStageSnapshot) -> dict[str, object]:
    return {
        "stage": stage.stage.value,
        "stage_order": stage.stage_order,
        "input_batch_id": stage.input_batch_id,
        "output_batch_id": stage.output_batch_id,
        "as_of": _time(stage.as_of),
        "state": stage.state.value,
        "input_count": stage.input_count,
        "output_count": stage.output_count,
        "rejected_count": stage.rejected_count,
        "pending_count": stage.pending_count,
        "failed_count": stage.failed_count,
        "not_selected_count": stage.not_selected_count,
        "reasons": [
            {"code": reason.code, "label": reason.label, "count": reason.count, "severity": reason.severity.value}
            for reason in stage.reasons
        ],
        "source_health": {
            "state": stage.source_health.state.value,
            "source_count": stage.source_health.source_count,
            "healthy_source_count": stage.source_health.healthy_source_count,
            "latest_success_at": _time(stage.source_health.latest_success_at),
            "age_seconds": stage.source_health.age_seconds,
        },
        **(
            {
                "operation_durations": [
                    {"operation": name, "duration_ms": duration} for name, duration in stage.operation_durations
                ]
            }
            if stage.operation_durations
            else {}
        ),
        "latency_ms": stage.latency_ms,
        "degraded": stage.degraded,
    }


def _serialize_pipeline_stage(
    stage: PipelineStageStatus | HistoricalStageStatus,
    snapshot: PipelineStageSnapshot | HistoricalStageSnapshot | None = None,
) -> dict[str, object]:
    return {
        "key": stage.key,
        "state": stage.state,
        "input_count": stage.input_count,
        "output_count": stage.output_count,
        "metric_ranges": [_serialize_pipeline_range(value) for value in stage.metric_ranges],
        "threshold": stage.threshold,
        "facets": [_serialize_pipeline_facet(value) for value in stage.facets],
        "reason_counts": [_serialize_pipeline_reason(value) for value in stage.reason_counts],
        "duration_ms": snapshot.latency_ms
        if snapshot is not None
        else stage.duration_ms
        if isinstance(stage, PipelineStageStatus)
        else None,
        "rejected_count": snapshot.rejected_count
        if snapshot is not None
        else stage.rejected_count
        if isinstance(stage, PipelineStageStatus)
        else None,
        "pending_count": snapshot.pending_count
        if snapshot is not None
        else stage.pending_count
        if isinstance(stage, PipelineStageStatus)
        else None,
        "failed_count": snapshot.failed_count
        if snapshot is not None
        else stage.failed_count
        if isinstance(stage, PipelineStageStatus)
        else None,
        "not_selected_count": snapshot.not_selected_count
        if snapshot is not None
        else stage.not_selected_count
        if isinstance(stage, PipelineStageStatus)
        else None,
    }


def _serialize_pipeline_range(value: PipelineMetricRange | HistoricalMetricRange) -> dict[str, object]:
    return {"metric": value.metric, "minimum": value.minimum, "maximum": value.maximum}


def _serialize_pipeline_facet(value: PipelineFacet | HistoricalFacet) -> dict[str, object]:
    return {"key": value.key, "count": value.count, "total": value.total}


def _serialize_pipeline_reason(value: PipelineReasonCount | HistoricalReasonCount) -> dict[str, object]:
    return {"reason": value.reason, "count": value.count}


def _serialize_close(point: FrozenClose) -> dict[str, object]:
    return {"date": point.trade_date.isoformat(), "price": point.price, "gain_pct": point.gain_pct}


def SerializeFreezeItem(item: FreezeItemView) -> dict[str, object]:
    return {
        "code": item.code,
        "name": item.name,
        "board": item.board,
        "industry": item.industry,
        "classified_industry": item.classified_industry,
        "group": item.group,
        "selected": item.selected,
        "rank": item.rank,
        "tier": _freeze_tier(item.selected, item.action),
        "selection_rank": item.selection_rank,
        "action": item.action,
        "action_reason": item.action_reason,
        **({"tomorrow_outcome": item.tomorrow_outcome.value} if item.tomorrow_outcome is not None else {}),
        **({"d25_outcome": item.d25_outcome.value} if item.d25_outcome is not None else {}),
        **({"actual_return_pct": item.actual_return_pct} if item.actual_return_pct is not None else {}),
        **({"d25_returns_pct": list(item.d25_returns_pct)} if item.d25_returns_pct is not None else {}),
        **({"performance": {
            "status": item.performance.status,
            "high_pct": item.performance.high_pct,
            "drawdown_pct": item.performance.drawdown_pct,
            "closes": [_serialize_close(point) for point in item.performance.closes],
            "quote_close": _serialize_close(item.performance.quote_close) if item.performance.quote_close else None,
            "retained_through": item.performance.retained_through.isoformat() if item.performance.retained_through else None,
        }} if item.performance is not None else {}),
        "score_status": item.score_status,
        "scores": {
            "ledger": ScoreLedgerPayload(item.score_ledger) if item.score_ledger is not None else None,
            "candidate": item.candidate_score,
            "local": item.local_score,
            "deepseek": item.deepseek_score,
            "deepseek_risk_penalty": item.deepseek_risk_penalty,
            "final": item.final_score,
            **({
                "model_signal_score": item.model_signal_score,
                "predicted_excess_return_pct": item.predicted_excess_return_pct,
                "estimated_cost_pct": item.estimated_cost_pct,
                "predicted_net_excess_pct": item.predicted_net_excess_pct,
                "model_disagreement_pct": item.model_disagreement_pct,
            } if item.model_signal_score is not None else {}),
            **({"target_probability": item.target_probability} if item.target_probability is not None else {}),
            **({
                "downside_probability": item.downside_probability,
                "neutral_probability": item.neutral_probability,
            } if item.downside_probability is not None else {}),
        },
        "risk_codes": list(item.risk_codes),
        "risk_details": [
            {"risk_code": detail.risk_code, "origin": detail.origin, "veto_applied": detail.veto_applied}
            for detail in item.risk_details
        ]
        if item.risk_details
        else None,
        "setup": {"type": item.setup_type} if item.setup_type is not None else None,
        "downside": (
            {
                "status": item.downside_status,
                "reasons": list(item.downside_reasons),
                "atr20_pct": item.downside_atr20_pct,
                "intraday_reversal_atr": item.downside_intraday_reversal_atr,
                "historical_drawdown_pct": item.downside_historical_drawdown_pct,
            }
            if item.downside_status is not None
            else None
        ),
        "review_outcome": item.review_outcome,
        "research_coverage": (
            {
                "evidence_count": item.research_evidence_count,
                "structured_risk_fact_count": item.research_risk_fact_count,
                "review_eligible": item.review_eligible,
                "components": _research_components(item.research_components),
            }
            if item.research_evidence_count is not None
            else None
        ),
        "anchor_quote": {
            "price": item.anchor_price,
            "source": item.anchor_source,
            "source_time": _time(item.anchor_time),
            "pct_change": item.anchor_daily_return_pct,
        },
        "anchor_to_now_pct": item.anchor_to_now_pct,
        "quote": {
            "price": item.price,
            "pct_change": item.pct_change,
            "amount": item.amount,
            "turnover_rate": item.turnover_rate,
            "market_cap": item.market_cap,
            "source": item.quote_source,
            "source_time": _time(item.quote_time),
            "status": item.quote_status,
        },
    }


def SerializeEvent(
    event: UnifiedPublishedEvent, *, event_queries: Callable[[str | None], UnifiedFreezeQueries] | None = None
) -> dict[str, object]:
    payload = event.payload
    common: dict[str, object] = {}
    if isinstance(payload, FreezeBatchPayload):
        profiles = {
            profile.profile: {
                freeze.strategy.value: _serialize_freeze_event(freeze, event_queries) for freeze in profile.freezes
            }
            for profile in payload.profiles
        }
        common.update(
            round_sequence=payload.round_sequence,
            profiles=profiles,
            published_strategies={profile: list(pair) for profile, pair in profiles.items()},
        )
        head_gaps = {
            profile.profile: [_serialize_head_gap(gap) for gap in profile.head_gaps]
            for profile in payload.profiles
            if profile.head_gaps
        }
        if head_gaps:
            common["round_head_gaps"] = head_gaps
    elif isinstance(payload, FreezeEventPayload):
        return _serialize_freeze_event(payload, event_queries)
    elif isinstance(payload, OverlayEventPayload):
        common.update(
            strategy=payload.strategy.value,
            trade_date=payload.trade_date,
            version=payload.version,
            parent_version=payload.parent_version,
            content_hash=payload.content_hash,
            snapshot_id=payload.parent_version,
            publication_id=payload.parent_version,
            projection_version=payload.projection_version,
            quotes=[_serialize_overlay_quote(quote) for quote in payload.quotes],
            scoring_profile=payload.profile,
        )
    elif isinstance(payload, ResearchEventPayload):
        common.update(surface=payload.surface, trade_date=payload.trade_date.isoformat())
    elif isinstance(payload, ResyncEventPayload):
        common["reason"] = payload.reason
    return common


def _serialize_head_gap(gap: ScoredHeadGap) -> dict[str, object]:
    return {
        "strategy": gap.strategy.value,
        "trade_date": gap.trade_date.isoformat(),
        "failed_at": _time(gap.failed_at),
        "reason": gap.reason,
    }


def _serialize_freeze_event(
    payload: FreezeEventPayload, event_queries: Callable[[str | None], UnifiedFreezeQueries] | None
) -> dict[str, object]:
    serialized: dict[str, object] = {

        "strategy": payload.strategy.value,
        "trade_date": payload.trade_date,
        "version": payload.version,
        "content_hash": payload.content_hash,
        "stage": payload.stage,
        "publication_id": payload.version,
        "scoring_profile": payload.profile,
    }
    if payload.replacement is not None:
        queries = event_queries(payload.profile) if event_queries is not None else None
        serialized.update(_serialize_freeze_replacement(payload, payload.replacement, queries))
    return serialized


def SerializeError(code: str, message: str) -> dict[str, object]:
    return {

        "error": {"code": code, "message": message},
    }


def _time(value: datetime | None) -> str | None:
    return value.isoformat() if value is not None else None


def _prediction_target(identity: str, strategy: Strategy | None = None) -> dict[str, object] | None:
    target = ParsePredictionTargetIdentity(identity)
    if target is None or (strategy is not None and target.strategy is not strategy):
        return None
    return {"identity": identity, "strategy": target.strategy.value, "threshold_bps": target.threshold_bps}


def _prediction_fields(
    strategy: Strategy, input_versions: tuple[tuple[str, str], ...], configured_target: PredictionTarget | None = None,
) -> dict[str, object]:
    identity = dict(input_versions).get("prediction_target")
    if identity is None and configured_target is not None:
        identity = configured_target.identity
    return {"prediction_target": _prediction_target(identity, strategy)} if identity is not None else {}


def _preview_fields(context: PreviewContext | None, generated_at: datetime | None) -> dict[str, object]:
    if context is None:
        return {}
    return {
        "run_mode": "preview",
        "market_trade_date": context.market_trade_date.isoformat(),
        "market_as_of": context.market_as_of.isoformat(),
        "generated_at": _time(generated_at),
    }


def _serialize_overlay_quote(quote: FreezeQuote) -> dict[str, object]:
    return {
        "code": quote.code,
        "price": quote.price,
        "pct_change": quote.pct_change,
        "amount": quote.amount,
        "turnover_rate": quote.turnover_rate,
        "market_cap": quote.market_cap,
        "source": quote.source,
        "source_time": _time(quote.source_time),
        "quote_status": "live",
        "at_upper_limit": quote.at_upper_limit,
    }


def _serialize_freeze_replacement(
    payload: FreezeEventPayload,
    replacement: FreezeReplacementPatch,
    queries: UnifiedFreezeQueries | None,
) -> dict[str, object]:
    diagnostics = replacement.selection_diagnostics
    industries = queries.event_industries(replacement.items) if queries is not None else {}
    projection_version = CurrentProjectionVersion(payload.version, replacement.initial_overlay_version, industries)
    # The publisher checks every initial overlay quote against its seat's immutable anchor.
    # A replay must never substitute quotes from a later overlay.
    quote_status = "live" if replacement.initial_overlay_version is not None else "freeze_anchor"

    def serialize_items(items: tuple[FreezeItem, ...]) -> list[dict[str, object]]:
        return [
            _serialize_freeze_patch_item(
                item, rank=rank, classified_industry=industries.get(item.code), quote_status=quote_status
            )
            for rank, item in enumerate(items, start=1)
        ]

    return {
        **_preview_fields(replacement.preview_context, replacement.observed_at),
        "snapshot_id": payload.version,
        "publication_id": payload.version,
        "projection_version": projection_version,
        "publication_sequence": replacement.publication_sequence,
        "etag": projection_version,
        "replace": True,
        "base_projection_version": "",
        "removed_codes": [],
        "removals": [],
        "upserts": serialize_items(replacement.items),
        "top_scores": serialize_items(replacement.top_scores),
        "view": "live",
        "current_trade_date": payload.trade_date,
        "phase": payload.stage,
        "published_at": _time(replacement.observed_at),
        **_model_use_fields(replacement.model_use),
        "strategy_version": replacement.strategy_version,
        "input_versions": dict(replacement.input_versions),
        **_prediction_fields(payload.strategy, replacement.input_versions),
        "fusion_mode": replacement.fusion_mode,
        "stale": False,
        "frozen": False,
        **({"frozen_at": None} if replacement.preview_context is not None else {}),
        "degraded_reasons": list(replacement.degraded_reasons),
        "read_reasons": [],
        "filter_reason_counts": dict(replacement.filter_reason_counts),
        "quality_counts": dict(diagnostics.quality_counts) if diagnostics else {},
        "coverage": {
            "candidate_count": replacement.coverage.candidate_count,
            "evaluated_count": replacement.coverage.evaluated_count,
            "rejected_count": replacement.coverage.rejected_count,
            "selected_count": replacement.coverage.selected_count,
            "executable_count": replacement.coverage.executable_count,
            "observation_count": replacement.coverage.observation_count,
            "unavailable_count": replacement.coverage.unavailable_count,
        },
        "selection_diagnostics": (
            {
                "maximum_final_score": diagnostics.maximum_final_score,
                "executable_threshold": diagnostics.executable_threshold,
                "observation_floor": diagnostics.observation_floor,
                "executable_limit": diagnostics.executable_limit,
                "observation_limit": diagnostics.observation_limit,
                "selected_executable_count": diagnostics.selected_executable_count,
                "selected_observation_count": diagnostics.selected_observation_count,
                "review_candidate_count": diagnostics.review_candidate_count,
                "empty_reason": diagnostics.empty_reason,
            }
            if diagnostics is not None
            else {}
        ),
        "pipeline": _serialize_pipeline(replacement.pipeline),
    }


def _serialize_freeze_patch_item(
    item: FreezeItem, *, rank: int, classified_industry: str | None, quote_status: str
) -> dict[str, object]:
    quote = item.quote
    components = dict(item.score_components)
    downside = item.downside
    coverage = item.research_coverage
    model = item.model_diagnostics
    return {
        "rank": rank,
        "selected": item.selected,
        "tier": _freeze_tier(item.selected, item.action.value),
        "selection_rank": item.selection_rank,
        "code": item.code,
        "name": item.name,
        "board": item.board.value,
        "industry": item.industry,
        "classified_industry": classified_industry,
        "price": quote.price if quote is not None else None,
        "pct_change": quote.pct_change if quote is not None else None,
        "turnover_rate": quote.turnover_rate if quote is not None else None,
        "amount": quote.amount if quote is not None else None,
        "market_cap": quote.market_cap if quote is not None else None,
        "source": quote.source if quote is not None else None,
        "source_time": _time(quote.source_time) if quote is not None else None,
        "quote_status": quote_status if quote is not None else "missing",
        "action": item.action.value,
        "action_reason": item.reason,
        "anchor_price": quote.price if quote is not None else None,
        "anchor_source_time": _time(quote.source_time) if quote is not None else None,
        "anchor_daily_return_pct": quote.pct_change if quote is not None else None,
        "setup": {"type": item.setup_type} if item.setup_type is not None else None,
        "downside": (
            {
                "status": downside.status,
                "reasons": list(downside.reasons),
                "atr20_pct": downside.atr20_pct,
                "intraday_reversal_atr": downside.intraday_reversal_atr,
                "historical_drawdown_pct": downside.historical_drawdown_pct,
            }
            if downside is not None
            else None
        ),
        "review_outcome": item.review_outcome,
        "research_coverage": (
            {
                "evidence_count": coverage.evidence_count,
                "structured_risk_fact_count": coverage.structured_risk_fact_count,
                "review_eligible": coverage.review_eligible,
                "components": _research_components(coverage.components),
            }
            if coverage is not None
            else None
        ),
        "scores": {
            "ledger": ScoreLedgerPayload(item.score_ledger) if item.score_ledger is not None else None,
            "candidate_score": item.candidate_score,
            "local_score": item.local_score,
            "deepseek_score": components.get("deepseek_score"),
            "deepseek_risk_penalty": components.get("deepseek_risk_penalty"),
            "final_score": item.final_score,
            **({"target_probability": item.target_probability} if item.target_probability is not None else {}),
            **({
                "downside_probability": item.downside_probability,
                "neutral_probability": item.neutral_probability,
            } if item.downside_probability is not None else {}),
            **({
                "model_signal_score": model.signal_score,
                "predicted_excess_return_pct": model.predicted_excess_return_pct,
                "estimated_cost_pct": model.estimated_cost_pct,
                "predicted_net_excess_pct": model.predicted_net_excess_pct,
                "model_disagreement_pct": model.model_disagreement_pct,
            } if model is not None else {}),
        },
        "risks": (
            [
                {"risk_code": detail.risk_code, "origin": detail.origin, "veto_applied": detail.veto_applied}
                for detail in item.risk_details
            ]
            if item.risk_details
            else [{"risk_code": code} for code in item.risk_codes]
        ),
    }


def _freeze_tier(selected: bool, action: str) -> str:
    if selected and action == "executable":
        return "recommend"
    if selected and action == "observe":
        return "watch"
    return "avoid"


def _research_components(components: ResearchComponentCoverage | None) -> dict[str, str] | None:
    if components is None:
        return None
    return {
        "financial": components.financial,
        "announcements": components.announcements,
        "pledge": components.pledge,
        "unlock": components.unlock,
    }


__all__ = ["SerializeFreezeItem", "SerializeFreezeView", "SerializeOutcomeSummary", "SerializeError", "SerializeEvent"]
