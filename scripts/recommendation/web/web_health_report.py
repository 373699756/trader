"""Project only the diagnostic evidence selected for the Web health report."""

from __future__ import annotations

from dataclasses import asdict
from datetime import datetime
from zoneinfo import ZoneInfo

from scripts.recommendation.web.web_health_contract import (
    PipelineSnapshot,
    ProjectionSnapshot,
    ScoringProfileSnapshot,
    WebPipelineStageSnapshot,
    WebSample,
)
from scripts.recommendation.web.web_health_findings import Finding

_SHANGHAI = ZoneInfo("Asia/Shanghai")


def BuildSampleReport(
    base_url: str,
    samples: tuple[WebSample, ...],
    findings: tuple[Finding, ...],
    *,
    strategies: tuple[str, ...],
    consecutive_zero_threshold: int,
) -> dict[str, object]:
    error_count = sum(finding.severity == "error" for finding in findings)
    warning_count = sum(finding.severity == "warning" for finding in findings)
    return {
        "status": "failed" if error_count else "degraded" if warning_count else "passed",
        "collected_at": datetime.now(_SHANGHAI).isoformat(),
        "target": base_url,
        "configuration": {
            "strategies": list(strategies),
            "sample_count": len(samples),
            "consecutive_zero_threshold": consecutive_zero_threshold,
        },
        "summary": {
            "successful_samples": sum(not sample.fetch_issues for sample in samples),
            "error_count": error_count,
            "warning_count": warning_count,
        },
        "findings": [_finding_payload(finding) for finding in findings],
        "samples": [_sample_payload(sample, strategies) for sample in samples],
    }


def _finding_payload(finding: Finding) -> dict[str, object]:
    return {
        "severity": finding.severity,
        "code": finding.code,
        "strategy": finding.strategy,
        "first_sample": finding.first_sample,
        "last_sample": finding.last_sample,
        "occurrences": finding.occurrences,
        "message": finding.message,
        "evidence": dict(finding.evidence),
    }


def _sample_payload(sample: WebSample, strategies: tuple[str, ...]) -> dict[str, object]:
    status = sample.status
    result: dict[str, object] = {}
    long_current = sample.freezes.get("long")
    if long_current is not None:
        result["long"] = {
            "current_projection": _projection_summary(long_current),
            "current_item_count": long_current.item_count,
            "available_quote_count": long_current.available_quote_count,
            "degraded_reasons": list(long_current.degraded_reasons),
        }
    for strategy in strategies:
        current = sample.freezes.get(strategy)
        quality = sample.strategy_quality(strategy)
        result[strategy] = {
            "status_projection": _projection_summary(status.strategies.get(strategy) if status is not None else None),
            "current_projection": _projection_summary(current),
            "committed_pipeline": _pipeline_payload(current.pipeline if current is not None else None),
            "current_item_count": current.item_count if current is not None else None,
            "empty_reason": current.empty_reason if current is not None else None,
            "input_quality_status": quality.status if quality is not None else None,
            "primary_blocker": quality.primary_blocker if quality is not None else None,
            "population_count": quality.population_count if quality is not None else None,
            "history_required_sessions": quality.history_required_sessions if quality is not None else None,
            "highest_final_score": quality.highest_final_score if quality is not None else None,
            "pipeline": _pipeline_payload(
                quality.pipeline if quality is not None else current.pipeline if current is not None else None
            ),
            "population_filter_reason_counts": (
                dict(quality.population_filter_reason_counts) if quality is not None else {}
            ),
            "candidate_filter_reason_counts": (
                dict(quality.candidate_filter_reason_counts) if quality is not None else {}
            ),
            "candidate_transient_reason_counts": (
                dict(quality.candidate_transient_reason_counts) if quality is not None else {}
            ),
            "candidate_optional_reason_counts": (
                dict(quality.candidate_optional_reason_counts) if quality is not None else {}
            ),
            "supply_reason_counts": dict(quality.supply_reason_counts) if quality is not None else {},
        }
    return {
        "sample": sample.sample_number,
        "collected_at": sample.collected_at,
        "runtime_status": status.runtime_status if status is not None else None,
        "runtime_started": status.runtime_started if status is not None else False,
        "deepseek_budget": {
            "enabled": status.deepseek_enabled if status else False,
            "available": status.deepseek_available if status else False,
            "budget_date": status.deepseek_budget_date if status else None,
            "used": status.deepseek_used if status else None,
            "remaining": status.deepseek_remaining if status else None,
            "error": status.deepseek_error if status else None,
        },
        "runtime_version": status.runtime_version if status is not None else None,
        "run_mode": status.run_mode if status is not None else None,
        "preview_state": status.preview_state if status is not None else None,
        "preview_error": status.preview_error if status is not None else None,
        "preview_started_at": status.preview_started_at if status is not None else None,
        "recommendation_round": asdict(status.recommendation_round)
        if status is not None and status.recommendation_round is not None else None,
        "stage_timings": [
            {"stage": timing.stage, "maximum_ms": timing.maximum_ms,
             "p50_ms": timing.p50_ms, "sample_count": timing.sample_count}
            for timing in status.stage_timings
        ] if status is not None else [],
        "phase": status.phase if status is not None else None,
        "degraded_reasons": list(status.degraded_reasons) if status is not None else [],
        "recent_errors": [
            {
                "code": issue.code,
                "strategy": issue.strategy,
                "stage": issue.stage,
                "severity": issue.severity,
                "count": issue.count,
                "recovery_status": issue.recovery_status,
                "occurred_at": issue.occurred_at,
                "last_occurred_at": issue.last_occurred_at,
                "resolved_at": issue.resolved_at,
            }
            for issue in status.recent_errors
        ]
        if status is not None
        else [],
        "event_sequence": status.event_sequence if status is not None else None,
        "scoring_profile": _scoring_profile_payload(status.scoring_profile if status is not None else None),
        "market": {
            "market_feature_rows": status.market_feature_rows if status is not None else None,
            "candidate_quote_cache_entries": status.candidate_quote_entries if status is not None else None,
            "candidate_quote_latest_source": status.candidate_quote_source if status is not None else None,
            "candidate_quote_age": (
                {
                    "p50_seconds": status.candidate_quote_age.p50_seconds,
                    "p95_seconds": status.candidate_quote_age.p95_seconds,
                    "maximum_seconds": status.candidate_quote_age.maximum_seconds,
                    "sample_count": status.candidate_quote_age.sample_count,
                }
                if status is not None
                else None
            ),
            "history_archive": (
                {
                    "state": status.history_health.state,
                    "snapshot_hash": status.history_health.snapshot_hash,
                    "data_cutoff": status.history_health.data_cutoff,
                    "universe_rows": status.history_health.universe_rows,
                    "covered_rows": status.history_health.covered_rows,
                    "coverage_ratio": status.history_health.coverage_ratio,
                    "error_count": status.history_health.error_count,
                    "maintenance_state": status.history_health.maintenance_state,
                    "maintenance_reason": status.history_health.maintenance_reason,
                    "maintenance_stage": status.history_health.maintenance_stage,
                    "maintenance_completed_units": status.history_health.maintenance_completed_units,
                    "maintenance_total_units": status.history_health.maintenance_total_units,
                }
                if status is not None
                else None
            ),
        },
        "company_research": (
            {
                "state": status.company_research.state,
                "running_codes": status.company_research.running_codes,
                "pending_codes": status.company_research.pending_codes,
                "completed_batches": status.company_research.completed_batches,
                "partial_batches": status.company_research.partial_batches,
                "failed_batches": status.company_research.failed_batches,
                "deferred_codes": status.company_research.deferred_codes,
                "cooldown_codes": status.company_research.cooldown_codes,
                "retry_wait_codes": status.company_research.retry_wait_codes,
                "next_retry_seconds": status.company_research.next_retry_seconds,
                "gated_offer_codes": status.company_research.gated_offer_codes,
                "short_circuited_batches": status.company_research.short_circuited_batches,
                "short_circuited_codes": status.company_research.short_circuited_codes,
                "tracked_code_gates": status.company_research.tracked_code_gates,
                "evicted_code_gates": status.company_research.evicted_code_gates,
                "batch_size": status.company_research.batch_size,
                "batch_budget_seconds": status.company_research.batch_budget_seconds,
                "success_cooldown_seconds": status.company_research.success_cooldown_seconds,
                "retry_delays_seconds": list(status.company_research.retry_delays_seconds),
                "trade_date": status.company_research.trade_date,
                "tracked_strategies": status.company_research.tracked_strategies,
                "tracked_output_codes": status.company_research.tracked_output_codes,
                "next_periodic_at": status.company_research.next_periodic_at,
                "intent_offer_count": status.company_research.intent_offer_count,
                "periodic_offer_count": status.company_research.periodic_offer_count,
                "result_count": status.company_research.result_count,
                "rescore_result_count": status.company_research.rescore_result_count,
            }
            if status is not None
            else None
        ),
        "strategies": result,
        "fetch_issues": [{"endpoint": issue.endpoint, "error_code": issue.error_code} for issue in sample.fetch_issues],
    }


def _projection_summary(payload: ProjectionSnapshot | None) -> dict[str, object]:
    return {
        "status": payload.status if payload is not None else None,
        "trade_date": payload.trade_date if payload is not None else None,
        "projection_version": payload.projection_version if payload is not None else None,
        "freeze_version": payload.freeze_version if payload is not None else None,
        "freeze_identity_known": payload.freeze_identity_known if payload is not None else False,
        "draft_version": payload.draft_version if payload is not None else None,
        "frozen": payload.frozen if payload is not None else None,
        "candidate_count": payload.coverage.candidate_count if payload is not None else None,
        "evaluated_count": payload.coverage.evaluated_count if payload is not None else None,
        "selected_count": payload.coverage.selected_count if payload is not None else None,
        "maximum_final_score": payload.maximum_final_score if payload is not None else None,
        "top_score_count": payload.top_score_count if payload is not None else None,
        "highest_top_score": payload.highest_top_score if payload is not None else None,
    }


def _scoring_profile_payload(payload: ScoringProfileSnapshot | None) -> dict[str, object]:
    return {
        "profile_id": payload.profile_id if payload is not None else None,
        "heads": (
            {
                strategy: {
                    "profile_id": head.profile_id,
                    "is_enable": head.is_enabled,
                    "model_id": head.model_id,
                    "model_hash": head.model_hash,
                    "request_count": head.request_count,
                    "candidate_count": head.candidate_count,
                    "predictor_batch_count": head.predictor_batch_count,
                    "cache_hit_count": head.cache_hit_count,
                    "score_scale": head.score_scale,
                    "production_authority": head.production_authority,
                    "training_label_cutoff": head.training_label_cutoff,
                }
                for strategy, head in payload.heads.items()
            }
            if payload is not None
            else {}
        ),
    }


def _pipeline_payload(payload: PipelineSnapshot | None) -> dict[str, object] | None:
    if payload is None:
        return None
    return {
        "current_stage": payload.current_stage,
        "stage_audit": {
            "observed": payload.committed_audit.observed,
            "stage_count": payload.committed_audit.stage_count,
            "continuous": not payload.committed_audit.invalid_fields if payload.committed_audit.observed else None,
            "invalid_fields": list(payload.committed_audit.invalid_fields),
            "stages": [_stage_payload(stage) for stage in payload.committed_audit.stages],
        },
        "stages": [_stage_payload(stage) for stage in payload.stages],
    }


def _stage_payload(stage: WebPipelineStageSnapshot) -> dict[str, object]:
    return {
        "key": stage.key,
        "state": stage.state,
        "input_count": stage.input_count,
        "output_count": stage.output_count,
        "rejected_count": stage.rejected_count,
        "pending_count": stage.pending_count,
        "failed_count": stage.failed_count,
        "not_selected_count": stage.not_selected_count,
        "duration_ms": stage.duration_ms,
        "reasons": [{"code": code, "count": count} for code, count in stage.reasons],
        "operation_durations": [
            {"operation": name, "duration_ms": duration} for name, duration in stage.operation_durations
        ],
        "facets": [{"key": facet.key, "count": facet.count, "total": facet.total} for facet in stage.facets],
    }
