"""JSON projection for the observable scheduler runtime status."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import asdict

from trader.recommendation.application.pipeline.freeze_publish.publication_io import PublicationIoSnapshot
from trader.recommendation.application.ports.loaded_profile import ScoringHeadRuntimeStatus, ScoringProfileRuntimeStatus
from trader.recommendation.application.ports.read_only_queries import InputQualityStatus
from trader.recommendation.application.runtime.cadence import CadencePlannerStatus
from trader.recommendation.application.runtime.runtime_issues import RuntimeIssue
from trader.recommendation.application.runtime.recommendation_round import RecommendationRoundStatus
from trader.recommendation.application.runtime.scheduler_runtime import SchedulerRuntime
from trader.recommendation.application.runtime.status import SchedulerRuntimeStatus
from trader.recommendation.domain.evidence.pipeline import (
    PipelineFacet,
    PipelineMetricRange,
    PipelineReasonCount,
    PipelineStageSnapshot,
    PipelineStageStatus,
    RecommendationPipelineStatus,
    StageState,
)
from trader.recommendation.domain.publication.models import Strategy
from trader.recommendation.infra.deepseek.reviewer import DeepSeekReviewer
from trader.training.infra.history.history_training_projection import ProjectHeadTrainingStatus


def RuntimeStatus(
    scheduler: SchedulerRuntime,
    reviewer: DeepSeekReviewer,
    market_health: Callable[[], Mapping[str, object]],
    scoring_profile: ScoringProfileRuntimeStatus | None = None,
) -> dict[str, object]:
    status = scheduler.status()
    deepseek = reviewer.status()
    raw_budget = deepseek.get("budget")
    deepseek_budget = (
        dict(raw_budget)
        if isinstance(raw_budget, Mapping)
        else {
            "available": False,
            "error": "budget_status_unavailable",
        }
    )
    try:
        market_data = dict(market_health())
    except (OSError, RuntimeError, TypeError, ValueError):
        market_data = {"status": "unavailable"}
    strategy_errors = dict(status.strategy_error_codes)
    recent_errors = [_runtime_issue_payload(issue) for issue in status.recent_errors]
    unresolved_issues = [issue for issue in status.recent_errors if issue.recovery_status == "active"]
    observer = asdict(status.observer)
    observer_error = status.observer.last_error_code
    degraded_reasons = [
        f"{issue.strategy.value}:{issue.code}" if issue.strategy is not None else issue.code
        for issue in unresolved_issues
    ]
    if observer_error:
        degraded_reasons.append(f"observer:{observer_error}")
    preview_failed = status.preview_context is not None and status.preview_state == "failed"
    if preview_failed:
        degraded_reasons.append(f"preview:{status.preview_error or 'preview_run_failed'}")
    io_failures = tuple(item for item in status.publication_io if item.state is StageState.FAILED)
    degraded_reasons.extend(
        f"{item.target.strategy.value}:publication_io:{item.operation}:{item.reasons[0].code}" for item in io_failures
    )
    input_failures = (*_input_failure_reasons(market_data), *_model_observation_failure_reasons(scoring_profile))
    degraded_reasons.extend(input_failures)
    issue_count = (
        len(unresolved_issues) + int(bool(observer_error)) + len(io_failures) + int(preview_failed) + len(input_failures)
    )
    health_level = (
        "error"
        if not status.running or any(issue.severity == "error" for issue in unresolved_issues)
        else "degraded"
        if issue_count
        else "normal"
    )
    return {
        "status": "running" if status.running else "stopped",
        "runtime_started": status.running,
        "runtime_version": status.config_version,
        "phase": status.phase.value,
        **_preview_status_payload(status),
        "deepseek_budget": deepseek_budget,
        "deepseek": deepseek,
        "market_data": market_data,
        "scoring_profile": _scoring_profile_payload(scoring_profile),
        "company_research": asdict(status.company_research),
        "degraded_reasons": degraded_reasons,
        "health": {"level": health_level, "issue_count": issue_count},
        "recent_errors": recent_errors,
        "last_error": status.last_error_code or (
            f"observer:{observer_error}" if observer_error else next(iter(input_failures), None)
        ),
        "observer": observer,
        "scheduler": {
            "config_version": status.config_version,
            "recommendation_round": _round_payload(status.recommendation_round),
            "last_finished_recommendation_round": _round_payload(status.last_finished_recommendation_round),
            "lanes": [asdict(lane) for lane in status.lanes],
            "hybrid_lanes": [asdict(lane) for lane in status.hybrid_lanes],
            "task_lanes": [asdict(lane) for lane in status.task_lanes],
            "cadence": _cadence_payload(status.cadence),
            "calendar": {
                "generation": status.session.generation,
                "discontinuity_reason": status.session.discontinuity_reason,
                "state": status.calendar.state,
                "trade_date": status.calendar.trade_date.isoformat()
                if status.calendar.trade_date is not None
                else None,
                "is_trading_day": status.calendar.is_trading_day,
                "consecutive_failure_count": status.calendar.consecutive_failure_count,
                "next_retry_at": (
                    status.calendar.next_retry_at.isoformat() if status.calendar.next_retry_at is not None else None
                ),
            },
            "control": {
                "running": status.control_running,
                "inflight": status.control_inflight,
                "rejected_count": status.control_rejected_count,
            },
            "strategy_errors": strategy_errors,
            "last_error_code": status.last_error_code,
            "refresh_failure_count": status.refresh_failure_count,
            "freeze_failure_count": status.freeze_failure_count,
            "review_failure_count": status.review_failure_count,
            "overlay_publish_count": status.overlay_publish_count,
            "overlay_failure_count": status.overlay_failure_count,
            "local_publish_count": status.local_publish_count,
            "hybrid_publish_count": status.hybrid_publish_count,
            "freeze_completed_count": status.freeze_completed_count,
            "seal_failure_count": status.seal_failure_count,
            "settlement_completed_count": status.settlement_completed_count,
            "settlement_failure_count": status.settlement_failure_count,
            "input_quality": InputQualityPayload(status.input_quality),
            "publication_io": [PublicationIoPayload(item) for item in status.publication_io],
        },
    }


def _input_failure_reasons(market_data: Mapping[str, object]) -> tuple[str, ...]:
    reasons: list[str] = []
    if market_data.get("status") == "unavailable":
        reasons.append("market_health_unavailable")
    if market_data.get("history_maintenance_state") in {"failed", "unavailable"}:
        reasons.append("history_inputs_unavailable")
    if market_data.get("published_history_observation_failure"):
        reasons.append("history_publication_observation_failed")
    reference = market_data.get("reference_publication")
    if isinstance(reference, Mapping):
        if reference.get("failure"):
            reasons.append("reference_inputs_unavailable")
        if reference.get("publication_observation_failure"):
            reasons.append("reference_publication_observation_failed")
    eligibility = market_data.get("issuer_eligibility")
    if isinstance(eligibility, Mapping) and eligibility.get("integrity_ok") is False:
        reasons.append("company_exclusions_unavailable")
    sources = market_data.get("sources")
    company = sources.get("company_evidence") if isinstance(sources, Mapping) else None
    if isinstance(company, Mapping):
        if error := company.get("last_error_code"):
            reasons.append(str(error))
        if company.get("publication_observation_failure"):
            reasons.append("company_publication_observation_failed")
    return tuple(reasons)


def _model_observation_failure_reasons(profile: ScoringProfileRuntimeStatus | None) -> tuple[str, ...]:
    if profile is None:
        return ()
    failed = {
        item.strategy
        for item in profile.maintenance
        if item.profile_id == profile.profile_id and item.owned and item.publication_observation_failure
        and item.strategy in {Strategy.TOMORROW, Strategy.D25}
    }
    return tuple(
        f"{strategy.value}:model_publication_observation_failed"
        for strategy in (Strategy.TOMORROW, Strategy.D25) if strategy in failed
    )


def _round_payload(status: RecommendationRoundStatus | None) -> dict[str, object] | None:
    if status is None:
        return None
    return {
        "sequence": status.sequence,
        "profiles": list(status.profiles),
        "outcome": status.outcome,
        "finished": status.finished,
        "elapsed_ms": status.elapsed_ms,
        "cleanup_ms": status.cleanup_ms,
        "pending_profiles": list(status.pending_profiles),
        "running_profiles": list(status.running_profiles),
        "staged_profiles": list(status.staged_profiles),
        "database": {
            "connection_attempts": status.database.connection_attempts,
            "statements": status.database.statements,
            "worker_inflight": status.database.worker_inflight,
            "worker_peak": status.database.worker_peak,
        },
    }


def _preview_status_payload(status: SchedulerRuntimeStatus) -> dict[str, object]:
    context = status.preview_context
    if context is None:
        return {}
    return {
        "run_mode": "preview",
        "preview_run_id": context.run_id,
        "market_trade_date": context.market_trade_date.isoformat(),
        "market_as_of": context.market_as_of.isoformat(),
        "preview_started_at": context.started_at.isoformat(),
        "preview_state": status.preview_state,
        "preview_error": status.preview_error,
    }


def PublicationIoPayload(item: PublicationIoSnapshot) -> dict[str, object]:
    health = item.source_health
    return {
        "stage": "action_publish",
        "count_unit": "operation",
        "attempt_id": item.attempt_id,
        "operation": item.operation,
        "strategy": item.target.strategy.value,
        "trade_date": item.target.trade_date.isoformat(),
        "freeze_version": item.target.freeze_version,
        "content_hash": item.target.content_hash,
        "sequence": item.target.sequence,
        "output_version": item.output_version,
        "as_of": item.as_of.isoformat(),
        "state": item.state.value,
        "input_count": item.input_count,
        "output_count": item.output_count,
        "rejected_count": item.rejected_count,
        "pending_count": item.pending_count,
        "failed_count": item.failed_count,
        "reasons": [
            {"code": reason.code, "count": reason.count, "severity": reason.severity.value} for reason in item.reasons
        ],
        "latency_ms": item.latency_ms,
        "source_health": {
            "state": health.state.value,
            "source_count": health.source_count,
            "healthy_source_count": health.healthy_source_count,
            "latest_success_at": health.latest_success_at.isoformat() if health.latest_success_at else None,
            "age_seconds": health.age_seconds,
        },
    }


def _scoring_profile_payload(status: ScoringProfileRuntimeStatus | None) -> dict[str, object]:
    if status is None:
        return {"profile_id": None, "heads": {}}
    return {
        "profile_id": status.profile_id,
        "maintenance": [ProjectHeadTrainingStatus(item) for item in status.maintenance],
        "heads": {
            strategy.value: _scoring_head_payload(head)
            for strategy, head in sorted(status.heads.items(), key=lambda item: item[0].value)
        },
    }


def _scoring_head_payload(status: ScoringHeadRuntimeStatus) -> dict[str, object]:
    return {
        "is_enable": status.is_enabled,
        "profile_id": status.profile_id,
        "model_id": status.model_id,
        "model_hash": status.model_hash,
        "scoring_version": status.scoring_version,
        "prediction_inflight_count": status.prediction_inflight_count,
        "activation_basis": status.activation_basis,
        "historical_status": status.historical_status,
        "historical_failure_reasons": list(status.historical_failure_reasons),
        "monitoring_mode": status.monitoring_mode,
        "automatic_model_update": status.automatic_model_update,
        "loss_probability_status": status.loss_probability_status,
        "training_anchor": status.training_anchor,
        "runtime_anchor": status.runtime_anchor,
        "point_in_time_parity": status.point_in_time_parity,
        "score_scale": status.score_scale,
        **({"prediction_target": status.prediction_target.identity} if status.prediction_target is not None else {}),
        "production_authority": status.production_authority,
        **(
            {"training_label_cutoff": status.training_label_cutoff.isoformat()}
            if status.training_label_cutoff is not None
            else {}
        ),
        "computation": {
            "candidate_count": status.computation.candidate_count,
            "request_count": status.computation.request_count,
            "cache_hit_count": status.computation.cache_hit_count,
            "predictor_batch_count": status.computation.predictor_batch_count,
            "computed_groups": list(status.computation.computed_groups),
            "reused_groups": list(status.computation.reused_groups),
            "stage_durations": [
                {
                    "calculator_group": item.calculator_group,
                    "execution_count": item.execution_count,
                    "last_duration_ms": item.last_duration_ms,
                    "cumulative_duration_ms": item.cumulative_duration_ms,
                }
                for item in status.computation.stage_durations
            ],
            "freeze_age_ms": status.computation.freeze_age_ms,
            "deadline_abandon_reason": status.computation.deadline_abandon_reason,
        },
    }


def _cadence_payload(status: CadencePlannerStatus) -> dict[str, object]:
    return {
        "market_sessions": {
            "morning_open": status.sessions.morning_open,
            "morning_close": status.sessions.morning_close,
            "afternoon_open": status.sessions.afternoon_open,
            "afternoon_close": status.sessions.afternoon_close,
        },
        "started_at": status.started_at.isoformat() if status.started_at is not None else None,
        "intervals": {
            task.value: {band.value: seconds for band, seconds in values.items()}
            for task, values in status.intervals.items()
        },
        "next_due": [
            {
                "trade_date": trade_date,
                "band": band.value,
                "task": task.value,
                "due_at": due.isoformat(),
            }
            for (trade_date, band, task), due in sorted(
                status.next_due.items(),
                key=lambda item: (item[0][0], item[0][1].value, item[0][2].value),
            )
        ],
        "schedule_points": [
            {
                "trade_date": key.trade_date,
                "schedule_point": key.schedule_point.value,
                "strategy": key.strategy,
                "status": state.status.value,
                "attempt_count": state.attempt_count,
                "updated_at": state.updated_at.isoformat(),
                "next_retry_at": state.next_retry_at.isoformat() if state.next_retry_at is not None else None,
            }
            for key, state in sorted(
                status.schedule_points.items(),
                key=lambda item: (item[0].trade_date, item[0].schedule_point.value, item[0].strategy),
            )
        ],
    }


def InputQualityPayload(statuses: tuple[InputQualityStatus, ...]) -> dict[str, object]:
    result: dict[str, object] = {}
    for status in statuses:
        summary = status.summary
        result[status.strategy.value] = {
            "status": status.status,
            "publishable": status.publishable,
            "population_count": status.population_count,
            "candidate_count": status.candidate_count,
            "candidate_feature_count": status.candidate_feature_count,
            "population_rejected_count": status.population_rejected_count,
            "candidate_rejected_count": status.candidate_rejected_count,
            "candidate_scored_count": status.candidate_scored_count,
            "security_master_covered_count": status.security_master_covered_count,
            "strategy_history_total": status.strategy_history_total,
            "history_covered_count": status.history_covered_count,
            "history_required_sessions": status.history_required_sessions,
            "candidate_feature_coverage_ratio": status.candidate_feature_coverage_ratio,
            "security_master_coverage_ratio": status.security_master_coverage_ratio,
            "history_coverage_ratio": status.history_coverage_ratio,
            "population_filter_reason_counts": dict(status.population_filter_reason_counts),
            "candidate_filter_reason_counts": dict(status.candidate_filter_reason_counts),
            "candidate_transient_reason_counts": dict(status.candidate_transient_reason_counts),
            "candidate_optional_reason_counts": dict(status.candidate_optional_reason_counts),
            "degraded_reasons": list(status.degraded_reasons),
            "data_pending_count": status.data_pending_count,
            "refresh_pending_count": status.refresh_pending_count,
            "pipeline": _pipeline_payload(status.pipeline),
            "stage_snapshots": [_stage_snapshot_payload(stage) for stage in status.stage_snapshots],
            "summary": {
                "trade_date": summary.trade_date.isoformat(),
                "quote_total_count": summary.quote_total_count,
                "quote_covered_count": summary.quote_covered_count,
                "quote_missing_count": summary.quote_missing_count,
                "security_identity_missing_count": summary.security_identity_missing_count,
                "latest_quote_source": summary.latest_quote_source,
                "latest_quote_source_time": (
                    summary.latest_quote_source_time.isoformat()
                    if summary.latest_quote_source_time is not None
                    else None
                ),
                "highest_final_score": summary.highest_final_score,
            },
            "supply_reason_counts": dict(status.supply_reason_counts),
            "primary_blocker": status.primary_blocker,
        }
    return result


def _pipeline_payload(pipeline: RecommendationPipelineStatus) -> dict[str, object]:
    return {
        "elapsed_ms": pipeline.elapsed_ms,
        "current_stage": pipeline.current_stage,
        "stages": [_pipeline_stage_payload(stage) for stage in pipeline.stages],
    }


def _stage_snapshot_payload(stage: PipelineStageSnapshot) -> dict[str, object]:
    return {
        "not_selected_count": stage.not_selected_count,
        "stage": stage.stage.value,
        "stage_order": stage.stage_order,
        "input_batch_id": stage.input_batch_id,
        "output_batch_id": stage.output_batch_id,
        "as_of": stage.as_of.isoformat(),
        "state": stage.state.value,
        "input_count": stage.input_count,
        "output_count": stage.output_count,
        "rejected_count": stage.rejected_count,
        "pending_count": stage.pending_count,
        "failed_count": stage.failed_count,
        "reasons": [
            {
                "code": reason.code,
                "label": reason.label,
                "count": reason.count,
                "severity": reason.severity.value,
            }
            for reason in stage.reasons
        ],
        "source_health": {
            "state": stage.source_health.state.value,
            "source_count": stage.source_health.source_count,
            "healthy_source_count": stage.source_health.healthy_source_count,
            "latest_success_at": (
                stage.source_health.latest_success_at.isoformat()
                if stage.source_health.latest_success_at is not None
                else None
            ),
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


def _pipeline_stage_payload(stage: PipelineStageStatus) -> dict[str, object]:
    return {
        "pending_count": stage.pending_count,
        "failed_count": stage.failed_count,
        "not_selected_count": stage.not_selected_count,
        "key": stage.key,
        "state": stage.state,
        "input_count": stage.input_count,
        "output_count": stage.output_count,
        "metric_ranges": [_pipeline_metric_payload(value) for value in stage.metric_ranges],
        "threshold": stage.threshold,
        "facets": [_pipeline_facet_payload(value) for value in stage.facets],
        "reason_counts": [_pipeline_reason_payload(value) for value in stage.reason_counts],
        "duration_ms": stage.duration_ms,
        "rejected_count": stage.rejected_count,
    }


def _pipeline_metric_payload(value: PipelineMetricRange) -> dict[str, object]:
    return {"metric": value.metric, "minimum": value.minimum, "maximum": value.maximum}


def _pipeline_facet_payload(value: PipelineFacet) -> dict[str, object]:
    return {"key": value.key, "count": value.count, "total": value.total}


def _pipeline_reason_payload(value: PipelineReasonCount) -> dict[str, object]:
    return {"reason": value.reason, "count": value.count}


def _runtime_issue_payload(issue: RuntimeIssue) -> dict[str, object]:
    return {
        "code": issue.code,
        "severity": issue.severity,
        "strategy": issue.strategy.value if issue.strategy is not None else None,
        "stage": issue.stage,
        "task": issue.task.value if issue.task is not None else None,
        "occurred_at": issue.occurred_at.isoformat(),
        "last_occurred_at": issue.last_occurred_at.isoformat(),
        "count": issue.count,
        "recovery_status": issue.recovery_status,
        "resolved_at": issue.resolved_at.isoformat() if issue.resolved_at is not None else None,
    }
