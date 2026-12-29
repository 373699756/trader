"""Public status fields shared by the read-only dashboard and its diagnostics."""

from __future__ import annotations

import math
from collections.abc import Mapping
from datetime import date, datetime, timedelta

from trader.recommendation.application.pipeline.freeze_publish.event_stream import UnifiedEventStreamStatus
from trader.recommendation.application.pipeline.freeze_publish.read_only_queries import (
    CompanySourceErrorCode,
    FreezeView,
    PublicTaskName,
)
from trader.recommendation.domain.publication.models import Strategy
from trader.recommendation.domain.scoring.profile_identity import SCORING_PROFILE_IDS

_MARKET_SOURCE_FAILURE_CODES = frozenset({
    "timeout", "deadline", "late", "circuit_open", "negative_cache", "cancelled", "superseded",
    "no_data", "resource_rejected", "rate_limited", "schema_invalid", "source_failed",
})
_INTRADAY_FAILURE_CODES = frozenset({
    "intraday_client_unavailable", "intraday_request_superseded", "intraday_batch_deadline",
    "intraday_batch_deferred", "intraday_source_failed", "intraday_empty", "intraday_series_incomplete",
    "intraday_stale", "intraday_out_of_order",
})
_DEEPSEEK_ZERO_CALL_REASONS = frozenset(
    {
        "disabled",
        "api_key_missing",
        "no_eligible_candidates",
        "all_candidates_cached",
        "budget_exhausted",
        "bucket_limit",
        "stage_limit",
        "daily_hard_limit",
        "circuit_open",
        "deadline_reached",
        "batch_skipped",
        "no_physical_attempt_recorded",
    }
)


def SerializeRuntimeStatus(
    runtime: Mapping[str, object], profile_id: str, available_profiles: tuple[str, ...],
    views: Mapping[Strategy, FreezeView], stream: UnifiedEventStreamStatus,
) -> dict[str, object]:
    return {
        "status": str(runtime.get("status", "running")),
        "phase": runtime.get("phase"),
        **_preview_status(runtime),
        "runtime_started": bool(runtime.get("runtime_started", True)),
        "runtime_version": runtime.get("runtime_version"),
        "company_research": _company_research(runtime),
        "scheduler": _mapping(runtime.get("scheduler")),
        "market_data": _market_data(runtime),
        "scoring_profile": _scoring_profile(runtime),
        "selected_profile": profile_id,
        "available_profiles": list(available_profiles),
        "last_error": runtime.get("last_error"),
        "deepseek_budget": _budget(runtime),
        "deepseek": _deepseek(runtime),
        "degraded_reasons": list(_reasons(runtime)),
        "health": _health(runtime),
        "recent_errors": _recent_errors(runtime),
        "strategies": {strategy.value: _strategy_status(view) for strategy, view in views.items()},
        "events": {
            "sequence": stream.sequence,
            "history_size": stream.history_size,
            "subscriber_count": stream.subscriber_count,
            "slow_subscriber_drops": stream.slow_subscriber_drops,
        },
    }


def _preview_status(runtime: Mapping[str, object]) -> dict[str, object]:
    if runtime.get("run_mode") != "preview":
        return {}
    return {
        "run_mode": "preview",
        **{
            name: _optional_string(runtime.get(name))
            for name in (
                "preview_run_id",
                "market_trade_date",
                "market_as_of",
                "preview_started_at",
                "preview_state",
                "preview_error",
            )
        },
    }


def _strategy_status(view: FreezeView) -> dict[str, object]:
    return {
        "status": view.status,
        "trade_date": view.trade_date.isoformat() if view.trade_date is not None else None,
        "freeze_version": view.freeze_version,
        "projection_version": (
            view.projection_version if view.freeze_version is not None or view.head_gap is not None else None
        ),
        "data_age_seconds": view.data_age_seconds,
        "stage": view.stage,
        "score_status": view.score_status,
        "frozen": view.frozen,
        "coverage": {
            "candidate_count": view.coverage.candidate_count,
            "evaluated_count": view.coverage.evaluated_count,
            "rejected_count": view.coverage.rejected_count,
            "selected_count": view.coverage.selected_count,
        },
        "degraded_reasons": list(view.degraded_reasons),
        "read_reasons": list(view.read_reasons),
    }


def _budget(runtime: Mapping[str, object]) -> Mapping[str, object]:
    direct = runtime.get("deepseek_budget")
    if isinstance(direct, Mapping):
        return _budget_mapping(direct)
    dependencies = runtime.get("dependencies")
    if isinstance(dependencies, Mapping):
        deepseek = dependencies.get("deepseek")
        if isinstance(deepseek, Mapping) and isinstance(deepseek.get("budget"), Mapping):
            budget = deepseek["budget"]
            if isinstance(budget, Mapping):
                return _budget_mapping(budget)
    return {"available": False, "error": "budget_status_unavailable"}


def _budget_mapping(raw: Mapping[object, object]) -> dict[str, object]:
    budget = _json_mapping(raw)
    if _non_negative_number(budget.get("limit")) is None:
        used = _non_negative_number(budget.get("used"))
        remaining = _non_negative_number(budget.get("remaining"))
        if used is not None and remaining is not None:
            total = used + remaining
            budget["limit"] = int(total) if total.is_integer() else total
    return budget


def _reference_publication(raw: object) -> dict[str, object]:
    if not isinstance(raw, Mapping):
        return {}
    return {
        "reference_publication": {
            field: raw[field]
            for field in ("loaded_identity", "disk_identity", "restart_required", "failure")
            if field in raw and _json_scalar(raw[field])
        } | _observation_failure(raw, "publication_observation_failure", "reference")
        | _calendar_coverage(raw.get("calendar"))
    }


def _calendar_day(value: object) -> bool:
    if not isinstance(value, str) or len(value) != 10:
        return False
    try:
        return date.fromisoformat(value).isoformat() == value
    except ValueError:
        return False


def _calendar_coverage(raw: object) -> dict[str, object]:
    if not isinstance(raw, Mapping) or not _calendar_day(raw.get("through")):
        return {}
    state, signal, remaining = raw.get("state"), raw.get("signal_date"), raw.get("remaining_sessions")
    if state == "unavailable":
        if signal is not None or remaining is not None:
            return {}
    elif (
        state not in ("ready", "expiring", "d25_incomplete", "windows_incomplete")
        or not _calendar_day(signal) or type(remaining) is not int or remaining < 0
    ):
        return {}
    result = {"state": state, "through": raw["through"], "signal_date": signal, "remaining_sessions": remaining}
    for name, size in (("tomorrow_dates", 1), ("d25_dates", 4)):
        days = raw.get(name)
        if not isinstance(days, (tuple, list)) or len(days) not in (0, size) or not all(map(_calendar_day, days)):
            return {}
        result[name] = list(days)
    return {"calendar": result}


def _observation_failure(raw: Mapping[object, object], field: str, source: str) -> dict[str, object]:
    if field not in raw:
        return {}
    value = raw[field]
    if value is None:
        return {field: None}
    if not isinstance(value, str) or len(value) > 128:
        return {}
    if (source == "model" and value in {
        "d25_probability_target_mismatch", "tomorrow_probability_training_contract_mismatch", "publication_busy",
    }
            or source != "model" and value == f"{source}_publication_unavailable"):
        return {field: value}
    prefix = f"{source}_observation:"
    name = value.removeprefix(prefix)
    if value.startswith(prefix) and name.isascii() and name.isidentifier():
        return {field: value}
    return {}


def _counts(raw: object, fields: tuple[str, ...]) -> dict[str, int]:
    if not isinstance(raw, Mapping):
        return {}
    return {key: count for key in fields if type(count := raw.get(key)) is int and count >= 0}


def _source_time(value: object) -> str | None:
    if not isinstance(value, str) or len(value) > 40:
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    return parsed.isoformat() if parsed.utcoffset() == timedelta(hours=8) else None


def _intraday_round(raw: object) -> dict[str, object] | None:
    if not isinstance(raw, Mapping):
        return None
    boards = raw.get("boards")
    if not isinstance(boards, Mapping):
        return None
    fields = ("planned", "sent", "reused", "undispatched", "no_data", "incomplete", "covered", "stale", "failed")
    result: dict[str, object] = {
        "checked_at": _source_time(raw.get("checked_at")),
        "completed_at": _source_time(raw.get("completed_at")),
        "latest_source_time": _source_time(raw.get("latest_source_time")),
        "boards": {
            board: _counts(boards[board], fields)
            for board in ("all", "main", "chinext", "star", "unknown") if board in boards
        },
    }
    error = raw.get("last_error_code")
    if "last_error_code" in raw and (error is None or isinstance(error, str) and error in _INTRADAY_FAILURE_CODES):
        result["last_error_code"] = error
    return result


def _market_data(runtime: Mapping[str, object]) -> dict[str, object]:
    raw = runtime.get("market_data")
    if not isinstance(raw, Mapping):
        return {}
    scalar_fields = (
        "status",
        "latest_source",
        "market_epoch",
        "reference_epoch",
        "market_feature_rows",
        "candidate_quote_cache_entries",
        "candidate_quote_latest_source",
        "history_universe_rows",
        "history_covered_rows",
        "history_coverage_ratio",
        "history_error_count",
        "published_history_state",
        "published_history_snapshot_hash",
        "published_history_disk_snapshot_hash",
        "outcome_history_snapshot_hash",
        "outcome_history_disk_snapshot_hash",
        "restart_required",
        "published_history_data_cutoff",
        "history_maintenance_state",
        "history_maintenance_reason",
        "history_maintenance_stage",
        "history_maintenance_completed_units",
        "history_maintenance_total_units",
        "history_maintenance_elapsed_seconds",
    )
    result = {field: raw[field] for field in scalar_fields if field in raw and _json_scalar(raw[field])}
    for key in ("measured_at", "intraday_tail_latest_source_time"):
        if key in raw:
            result[key] = _source_time(raw[key])
    if "intraday_tail_round" in raw:
        result["intraday_tail_round"] = _intraday_round(raw["intraday_tail_round"])
    result.update(_counts(raw, (
        "intraday_tail_requested_rows", "intraday_tail_covered_rows", "corporate_risk_evidence_covered_count",
        "research_verified_count", "research_partial_count", "research_unavailable_count",
    )))
    if "research_component_coverage" in raw:
        result["research_component_coverage"] = _counts(
            raw["research_component_coverage"], ("financial", "announcements", "pledge", "unlock")
        )
    result.update(_observation_failure(raw, "published_history_observation_failure", "history"))
    result.update(_issuer_eligibility(raw.get("issuer_eligibility")))
    result.update(_reference_publication(raw.get("reference_publication")))
    for field in ("market_quote_age", "candidate_quote_age"):
        value = raw.get(field)
        if isinstance(value, Mapping):
            result[field] = {
                key: value[key]
                for key in (
                    "sample_count",
                    "p50_seconds",
                    "p95_seconds",
                    "maximum_seconds",
                    "latest_source_time",
                )
                if key in value and _json_scalar(value[key])
            }
    security_master = raw.get("security_master")
    if isinstance(security_master, Mapping):
        result["security_master"] = {
            key: security_master[key]
            for key in (
                "total_rows",
                "listing_date_rows",
                "listing_age_rows",
                "complete_rows",
                "provider",
                "tushare_required",
                "persistence_schedule_error_count",
            )
            if key in security_master and _json_scalar(security_master[key])
        }
    sources = raw.get("sources")
    if isinstance(sources, Mapping):
        safe_sources: dict[str, object] = {}
        source_fields = (
            "planned_count",
            "physical_fetch_inflight_count",
            "success_count",
            "error_count",
            "timeout_count",
            "circuit_open",
            "last_latency_ms",
            "p50_latency_ms",
            "p95_latency_ms",
            "data_age_seconds",
            "enabled",
            "access_points",
            "history_mode",
            "minute_call_limit",
            "daily_call_limit",
            "process_api_attempts_last_minute",
            "process_api_attempts_today",
            "process_remaining_calls_today",
            "local_rate_limit_count",
            "snapshot_rows",
            "invalid_rows",
            "listing_date_rows",
            "last_error_code",
            "timeout_seconds",
            "loaded_identity",
            "disk_identity",
            "restart_required",
        )
        for name, value in sorted(sources.items(), key=lambda item: str(item[0]))[:8]:
            if not isinstance(value, Mapping):
                continue
            projected_source = {
                field: value[field] for field in source_fields if field in value and _json_scalar(value[field])
            }
            if (
                name in ("tencent_market", "sina")
                and projected_source.get("last_error_code") not in _MARKET_SOURCE_FAILURE_CODES
            ):
                projected_source.pop("last_error_code", None)
            if name == "company_evidence":
                if "last_error_code" in value:
                    projected_source["last_error_code"] = CompanySourceErrorCode(value["last_error_code"])
                for field in ("planned_count", "success_count", "error_count"):
                    projected_source.pop(field, None)
                projected_source.update(_counts(value, (
                    "planned_count", "success_count", "error_count", "financial_scoring_observation_count",
                )))
                projected_source.update(_observation_failure(value, "publication_observation_failure", "company"))
            safe_sources[str(name)[:32]] = projected_source
        result["sources"] = safe_sources
    if changes := _market_changes(raw.get("market_changes")):
        result["market_changes"] = changes
    canonical_snapshot = raw.get("canonical_snapshot")
    if isinstance(canonical_snapshot, Mapping):
        projected_snapshot = {
            key: canonical_snapshot[key]
            for key in (
                "observed_at",
                "merge_epoch",
                "market_epoch",
                "reference_epoch",
                "conflicts",
                "degraded_reasons",
                "failure_categories",
                "status",
            )
            if key in canonical_snapshot
            and (_json_scalar(canonical_snapshot[key]) or isinstance(canonical_snapshot[key], (tuple, list)))
        }
        ages = canonical_snapshot.get("source_ages_seconds")
        if isinstance(ages, Mapping):
            projected_snapshot["source_ages_seconds"] = {
                str(source): value for source, value in ages.items() if _json_scalar(value)
            }
        if projected_snapshot:
            result["canonical_snapshot"] = projected_snapshot
    if waterfall := _latency_waterfall(raw.get("latency_waterfall")):
        result["latency_waterfall"] = waterfall
    return result


def _company_research(runtime: Mapping[str, object]) -> dict[str, object]:
    raw = runtime.get("company_research")
    if not isinstance(raw, Mapping):
        return {}
    scalar_fields = (
        "state",
        "trade_date",
        "tracked_strategies",
        "tracked_output_codes",
    )
    result = {field: raw[field] for field in scalar_fields if field in raw and _json_scalar(raw[field])}
    return result


def _issuer_eligibility(raw: object) -> dict[str, object]:
    if not isinstance(raw, Mapping):
        return {}
    eligibility = {
        key: raw[key]
        for key in (
            "fact_count",
            "excluded_count",
            "manifest_hash",
            "integrity_ok",
            "persistence_error_count",
            "pending_persistence_count",
            "last_error",
        )
        if key in raw and _json_scalar(raw[key])
    }
    reason_counts = raw.get("reason_counts")
    if isinstance(reason_counts, Mapping):
        eligibility["reason_counts"] = {
            str(reason)[:64]: count
            for reason, count in sorted(reason_counts.items(), key=lambda item: str(item[0]))[:32]
            if isinstance(count, int) and not isinstance(count, bool) and count >= 0
        }
    return {"issuer_eligibility": eligibility}


def _scoring_profile(runtime: Mapping[str, object]) -> dict[str, object]:
    raw = runtime.get("scoring_profile")
    if not isinstance(raw, Mapping):
        return {"profile_id": None, "heads": {}}
    profile_id = raw.get("profile_id")
    heads = raw.get("heads")
    if not isinstance(profile_id, str) or not isinstance(heads, Mapping):
        return {"profile_id": None, "heads": {}}
    return {
        "profile_id": profile_id,
        "maintenance": _training_maintenance(raw.get("maintenance")),
        "heads": {
            strategy: _scoring_head(head)
            for strategy, head in sorted(heads.items(), key=lambda item: str(item[0]))
            if strategy in {"tomorrow", "d25"} and isinstance(head, Mapping)
        },
    }


def _training_maintenance(raw: object) -> list[dict[str, object]]:
    if not isinstance(raw, (list, tuple)):
        return []
    result: list[dict[str, object]] = []
    for row in raw[: len(SCORING_PROFILE_IDS) * 2]:
        if not isinstance(row, Mapping):
            continue
        item = {
            key: row[key]
            for key in (
                "profile_id",
                "strategy",
                "owned",
                "restart_required",
                "training_due",
                "training_due_reason",
                "current_label_cutoff",
                "matured_label_days_since_training",
                "failure",
            )
            if key in row and _json_scalar(row[key])
        }
        item.update(_observation_failure(row, "publication_observation_failure", "model"))
        for key in ("loaded", "disk"):
            identity = row.get(key)
            item[key] = (
                {
                    field: identity[field]
                    for field in (
                        "model_hash",
                        "publication_hash",
                        "label_cutoff",
                        "training_history_hash",
                        "training_run_hash",
                    )
                    if field in identity and _json_scalar(identity[field])
                }
                if isinstance(identity, Mapping)
                else None
            )
        result.append(item)
    return result


def _scoring_head(raw: Mapping[object, object]) -> dict[str, object]:
    result = {
        field: raw[field]
        for field in (
            "is_enable",
            "status",
            "profile_id",
            "model_id",
            "model_hash",
            "scoring_version",
            "prediction_inflight_count",
            "activation_basis",
            "historical_status",
            "monitoring_mode",
            "automatic_model_update",
            "loss_probability_status",
            "training_anchor",
            "runtime_anchor",
            "point_in_time_parity",
            "score_scale",
            "production_authority",
            "training_label_cutoff",
            "prediction_target",
        )
        if field in raw and _json_scalar(raw[field])
    }
    failures = raw.get("historical_failure_reasons")
    if isinstance(failures, (tuple, list)):
        result["historical_failure_reasons"] = [str(item) for item in failures if isinstance(item, str)]
    computation = raw.get("computation")
    if isinstance(computation, Mapping):
        result["computation"] = _model_computation(computation)
    return result


def _model_computation(raw: Mapping[str, object]) -> dict[str, object]:
    result: dict[str, object] = {
        field: raw[field]
        for field in (
            "candidate_count",
            "request_count",
            "cache_hit_count",
            "predictor_batch_count",
            "freeze_age_ms",
            "deadline_abandon_reason",
        )
        if field in raw and (_json_scalar(raw[field]) or raw[field] is None)
    }
    for field in ("computed_groups", "reused_groups"):
        value = raw.get(field)
        if isinstance(value, (tuple, list)):
            result[field] = [str(item) for item in value if isinstance(item, str)]
    durations = raw.get("stage_durations")
    result["stage_durations"] = (
        [
            {
                field: item[field]
                for field in (
                    "calculator_group",
                    "execution_count",
                    "last_duration_ms",
                    "cumulative_duration_ms",
                )
                if field in item and _json_scalar(item[field])
            }
            for item in durations
            if isinstance(item, Mapping)
        ]
        if isinstance(durations, (tuple, list))
        else []
    )
    return result


def _market_changes(value: object) -> dict[str, object]:
    if not isinstance(value, Mapping):
        return {}
    return {
        field: value[field]
        for field in ("merge_epoch", "inserted", "updated", "removed", "dirty")
        if field in value and _json_scalar(value[field])
    }


def _latency_waterfall(value: object) -> dict[str, object]:
    if not isinstance(value, Mapping):
        return {}
    fields = (
        "sample_capacity",
        "trace_capacity",
        "stage_capacity",
        "pending_trace_count",
        "planned_count",
        "completed_count",
        "failed_count",
        "timeout_count",
        "superseded_count",
        "dropped_count",
        "dropped_stage_count",
    )
    result = {field: value[field] for field in fields if field in value and _json_scalar(value[field])}
    stages = value.get("stages")
    if isinstance(stages, Mapping):
        result["stages"] = {
            str(name)[:64]: {
                field: stage[field]
                for field in ("sample_count", "p50_ms", "p95_ms", "maximum_ms")
                if field in stage and _json_scalar(stage[field])
            }
            for name, stage in sorted(stages.items(), key=lambda item: str(item[0]))[:64]
            if isinstance(stage, Mapping)
        }
    return result


def _json_scalar(value: object) -> bool:
    return value is None or isinstance(value, (str, bool, int)) or isinstance(value, float) and math.isfinite(value)


def _non_negative_number(value: object) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    numeric = float(value)
    return numeric if math.isfinite(numeric) and numeric >= 0.0 else None


def _deepseek(runtime: Mapping[str, object]) -> dict[str, object]:
    raw = runtime.get("deepseek")
    if not isinstance(raw, Mapping):
        dependencies = runtime.get("dependencies")
        raw = dependencies.get("deepseek") if isinstance(dependencies, Mapping) else None
    status = raw if isinstance(raw, Mapping) else {}
    enabled = status.get("enabled") is True
    configured = status.get("configured") is True
    attempts = status.get("last_physical_attempts")
    physical_attempts = (
        attempts if isinstance(attempts, int) and not isinstance(attempts, bool) and attempts >= 0 else 0
    )
    acceptance = status.get("physical_call_acceptance")
    raw_reason = acceptance.get("zero_call_reason") if isinstance(acceptance, Mapping) else None
    reason = raw_reason if raw_reason in _DEEPSEEK_ZERO_CALL_REASONS else ""
    if physical_attempts == 0 and not reason:
        reason = "disabled" if not enabled else "api_key_missing" if not configured else "no_physical_attempt_recorded"
    return {
        "enabled": enabled,
        "configured": configured,
        "physical_attempts": physical_attempts,
        "zero_call_reason": reason,
    }


def _reasons(runtime: Mapping[str, object]) -> tuple[str, ...]:
    reasons = runtime.get("degraded_reasons", ())
    if isinstance(reasons, (list, tuple)):
        return tuple(str(reason) for reason in reasons)
    return ()


def _health(runtime: Mapping[str, object]) -> dict[str, object]:
    direct = runtime.get("health")
    recent = _recent_errors(runtime)
    unresolved_count = sum(1 for issue in recent if issue["recovery_status"] == "active")
    level = ""
    issue_count = unresolved_count
    if isinstance(direct, Mapping):
        raw_level = direct.get("level")
        if raw_level in {"normal", "degraded", "error"}:
            level = str(raw_level)
        raw_count = direct.get("issue_count")
        if isinstance(raw_count, int) and not isinstance(raw_count, bool) and raw_count >= 0:
            issue_count = min(raw_count, 20)
    if not level:
        level = "error" if runtime.get("runtime_started") is False else "degraded" if _reasons(runtime) else "normal"
    return {"level": level, "issue_count": issue_count}


def _recent_errors(runtime: Mapping[str, object]) -> list[dict[str, object]]:
    raw = runtime.get("recent_errors")
    if not isinstance(raw, (list, tuple)):
        return []
    result: list[dict[str, object]] = []
    for item in raw[:20]:
        if not isinstance(item, Mapping):
            continue
        code = _optional_string(item.get("code"))
        stage = _optional_string(item.get("stage"))
        if code is None or stage is None:
            continue
        severity = item.get("severity") if item.get("severity") in {"degraded", "error"} else "degraded"
        recovery = item.get("recovery_status") if item.get("recovery_status") in {"active", "recovered"} else "active"
        count = item.get("count")
        task = _optional_string(item.get("task"))
        result.append(
            {
                "code": code,
                "severity": severity,
                "strategy": _optional_string(item.get("strategy")),
                "stage": stage,
                "task": PublicTaskName(task),
                "occurred_at": _optional_string(item.get("occurred_at")),
                "last_occurred_at": _optional_string(item.get("last_occurred_at")),
                "count": count if isinstance(count, int) and not isinstance(count, bool) and count > 0 else 1,
                "recovery_status": recovery,
                "resolved_at": _optional_string(item.get("resolved_at")),
            }
        )
    return result


def _optional_string(value: object) -> str | None:
    if not isinstance(value, str):
        return None
    stripped = value.strip()
    return stripped[:128] if stripped else None


def _mapping(value: object) -> dict[str, object]:
    return _json_mapping(value) if isinstance(value, Mapping) else {}


def _json_mapping(value: Mapping[object, object]) -> dict[str, object]:
    result: dict[str, object] = {}
    for key, item in value.items():
        if isinstance(item, Mapping):
            result[str(key)] = _json_mapping(item)
        elif isinstance(item, (list, tuple)):
            result[str(key)] = [_json_mapping(nested) if isinstance(nested, Mapping) else nested for nested in item]
        else:
            result[str(key)] = item
    return result


__all__ = ["SerializeRuntimeStatus"]
