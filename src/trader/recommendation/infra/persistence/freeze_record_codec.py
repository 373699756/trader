"""Current-schema JSON codec for immutable formal freeze records."""

from __future__ import annotations

import json
from datetime import date, datetime
from typing import Literal, TypeAlias, cast
from zoneinfo import ZoneInfo

from trader.infra.serialization.fields import AsSequence
from trader.recommendation.domain.market.models import Board
from trader.recommendation.domain.market.research import ResearchComponentCoverage, ResearchComponentStatus
from trader.recommendation.domain.publication.freeze_identity import (
    CommitKind,
    CommittedFreezeRecord,
    CommittedRecordIdentityPayload,
    FreezeDownside,
    FreezeItem,
    FreezeModelDiagnostics,
    FreezeQuote,
    FreezeResearchCoverage,
    FreezeRiskDisclosure,
    FreezeStage,
    ScoredFreeze,
    SelectionDiagnostics,
)
from trader.recommendation.domain.publication.historical_pipeline import (
    HistoricalFacet,
    HistoricalMetricRange,
    HistoricalPipelineAudit,
    HistoricalPipelineStage,
    HistoricalReasonCount,
    HistoricalSeverity,
    HistoricalSourceHealth,
    HistoricalSourceState,
    HistoricalStageReason,
    HistoricalStageSnapshot,
    HistoricalStageState,
    HistoricalStageStatus,
)
from trader.recommendation.domain.publication.model_use import ModelUse
from trader.recommendation.domain.publication.models import RecommendationAction, Strategy
from trader.recommendation.infra.persistence.score_ledger_codec import DecodeScoreLedger
from trader.training.infra.model_quality import DecodeModelQuality

_Json: TypeAlias = str | int | float | bool | None | list["_Json"] | dict[str, "_Json"]
_SHANGHAI = ZoneInfo("Asia/Shanghai")
_RECORD_FIELDS = frozenset(
    {
        "freeze",
        "freeze_version",
        "freeze_hash",
        "committed_at",
        "commit_kind",
        "payload_hash",
        "version",
    }
)
_FREEZE_FIELDS = frozenset(
    {
        "strategy",
        "trade_date",
        "sequence",
        "observed_at",
        "stage",
        "parent_version",
        "input_versions",
        "config_version",
        "strategy_version",
        "items",
        "filter_aggregates",
        "degraded_reasons",
        "selection_diagnostics",
    }
)
_FREEZE_OPTIONAL_FIELDS = frozenset({"population_count", "rejected_count", "pipeline", "is_formal", "model_use"})
_ITEM_FIELDS = frozenset(
    {
        "code",
        "action",
        "selected",
        "rank",
        "candidate_score",
        "local_score",
        "final_score",
        "score_components",
        "risk_codes",
        "reason",
        "board",
        "selection_rank",
        "setup_type",
        "downside",
        "review_outcome",
        "research_coverage",
    }
)
_ITEM_OPTIONAL_FIELDS = frozenset({
    "name", "industry", "quote", "model_diagnostics", "tomorrow_probability", "d25_probability", "risk_details", "score_ledger",
    "downside_probability", "neutral_probability",
})
_DOWNSIDE_FIELDS = frozenset({"status", "reasons", "atr20_pct", "intraday_reversal_atr", "historical_drawdown_pct"})
_RESEARCH_FIELDS = frozenset({"evidence_count", "structured_risk_fact_count", "review_eligible"})
_MODEL_DIAGNOSTIC_FIELDS = frozenset(
    {
        "signal_score",
        "predicted_excess_return_pct",
        "estimated_cost_pct",
        "predicted_net_excess_pct",
    }
)
_MODEL_DIAGNOSTIC_OPTIONAL_FIELDS = frozenset({"model_disagreement_pct", "target_probability"})
_SELECTION_FIELDS = frozenset(
    {
        "maximum_final_score",
        "executable_threshold",
        "observation_floor",
        "executable_limit",
        "observation_limit",
        "selected_executable_count",
        "selected_observation_count",
        "review_candidate_count",
        "empty_reason",
    }
)
_SELECTION_OPTIONAL_FIELDS = frozenset({"evaluated_count", "quality_counts"})
_QUOTE_FIELDS = frozenset(
    {
        "code",
        "price",
        "pct_change",
        "amount",
        "turnover_rate",
        "market_cap",
        "source",
        "source_time",
        "data_version",
    }
)
_PIPELINE_FIELDS = frozenset({"current_stage", "stages"})
_PIPELINE_STAGE_FIELDS = frozenset(
    {"key", "state", "input_count", "output_count", "metric_ranges", "threshold", "facets", "reason_counts"}
)
_PIPELINE_RANGE_FIELDS = frozenset({"metric", "minimum", "maximum"})
_PIPELINE_FACET_FIELDS = frozenset({"key", "count", "total"})
_PIPELINE_REASON_FIELDS = frozenset({"reason", "count"})


def CommittedRecordBytes(record: CommittedFreezeRecord) -> bytes:
    """Encode one current-schema record using its canonical persisted shape."""

    payload = CommittedRecordIdentityPayload(record)
    payload["payload_hash"] = record.payload_hash
    payload["version"] = record.version
    return json.dumps(payload, ensure_ascii=True, allow_nan=False, sort_keys=True, separators=(",", ":")).encode()


def CommittedRecordFromBytes(payload: bytes) -> CommittedFreezeRecord:
    """Decode and identity-check one current-schema formal record."""

    raw = json.loads(payload.decode("utf-8"))
    value = _object(raw, "formal freeze payload", required=_RECORD_FIELDS)
    freeze_raw = _object(
        value.get("freeze"),
        "freeze",
        required=_FREEZE_FIELDS,
        optional=_FREEZE_OPTIONAL_FIELDS,
    )
    freeze = ScoredFreeze(
        strategy=Strategy(_text(freeze_raw, "strategy")),
        trade_date=date.fromisoformat(_text(freeze_raw, "trade_date")),
        sequence=_integer(freeze_raw, "sequence"),
        observed_at=_shanghai_datetime(_text(freeze_raw, "observed_at")),
        stage=cast(FreezeStage, _text(freeze_raw, "stage")),
        parent_version=_optional_text(freeze_raw.get("parent_version")),
        input_versions=_pairs(freeze_raw.get("input_versions"), "input_versions"),
        config_version=_text(freeze_raw, "config_version"),
        strategy_version=_text(freeze_raw, "strategy_version"),
        items=tuple(DecodeFreezeItem(item) for item in _list(freeze_raw.get("items"), "items")),
        filter_aggregates=_count_pairs(freeze_raw.get("filter_aggregates")),
        degraded_reasons=tuple(_strings(freeze_raw.get("degraded_reasons"), "degraded_reasons")),
        population_count=_optional_integer(freeze_raw.get("population_count"), "population_count"),
        rejected_count=_optional_integer(freeze_raw.get("rejected_count"), "rejected_count"),
        selection_diagnostics=DecodeSelectionDiagnostics(freeze_raw.get("selection_diagnostics")),
        pipeline=DecodeFreezePipeline(freeze_raw.get("pipeline")),
        is_formal=_boolean(freeze_raw, "is_formal") if "is_formal" in freeze_raw else False,
        model_use=DecodeModelUse(freeze_raw["model_use"]) if "model_use" in freeze_raw else None,
        _from_committed_record=True,
    )
    persisted_version = _text(value, "freeze_version")
    if persisted_version != freeze.version:
        raise ValueError("formal freeze payload freeze identity mismatch")
    record = CommittedFreezeRecord(
        freeze=freeze,
        committed_at=_shanghai_datetime(_text(value, "committed_at")),
        commit_kind=cast(CommitKind, _text(value, "commit_kind")),
    )
    if value.get("freeze_version") != freeze.version or value.get("freeze_hash") != freeze.content_hash:
        raise ValueError("formal freeze payload freeze identity mismatch")
    persisted_record_version = _text(value, "version")
    if value.get("payload_hash") != record.payload_hash or persisted_record_version != record.version:
        raise ValueError("formal freeze payload identity mismatch")
    canonical = json.dumps(value, ensure_ascii=True, allow_nan=False, sort_keys=True, separators=(",", ":")).encode()
    if canonical != CommittedRecordBytes(record):
        raise ValueError("formal freeze payload is not the complete canonical structure")
    return record


def DecodeModelUse(raw: object) -> ModelUse:
    value = _object(raw, "freeze model use", required=frozenset({
        "model_hash", "quality", "generated_at", "adopted_at", "quote_as_of", "prediction_dates",
    }))
    return ModelUse(
        _text(value, "model_hash"), DecodeModelQuality(value["quality"]),
        _shanghai_datetime(_text(value, "generated_at")), _shanghai_datetime(_text(value, "adopted_at")),
        _shanghai_datetime(_text(value, "quote_as_of")),
        tuple(date.fromisoformat(day) for day in _strings(value["prediction_dates"], "prediction_dates")),
    )


def DecodeFreezeItem(raw: object) -> FreezeItem:
    value = _object(raw, "freeze item", required=_ITEM_FIELDS, optional=_ITEM_OPTIONAL_FIELDS)
    return FreezeItem(
        code=_text(value, "code"),
        action=RecommendationAction(_text(value, "action")),
        selected=_boolean(value, "selected"),
        rank=_integer(value, "rank"),
        candidate_score=_optional_number(value.get("candidate_score")),
        local_score=_number(value, "local_score"),
        final_score=_number(value, "final_score"),
        score_components=_score_pairs(value.get("score_components")),
        score_ledger=DecodeScoreLedger(value["score_ledger"]) if value.get("score_ledger") is not None else None,
        risk_codes=tuple(_strings(value.get("risk_codes"), "risk_codes")),
        risk_details=tuple(_risk_detail_from_json(item) for item in _list(value["risk_details"], "risk details"))
        if "risk_details" in value
        else (),
        reason=_text(value, "reason"),
        board=Board(_text(value, "board")),
        selection_rank=_integer(value, "selection_rank"),
        name=_optional_display_text(value.get("name"), "freeze item name"),
        industry=_optional_display_text(value.get("industry"), "freeze item industry"),
        quote=_freeze_quote_from_json(value.get("quote")),
        setup_type=_optional_text(value.get("setup_type")),
        downside=_downside_from_json(value.get("downside")),
        review_outcome=_optional_text(value.get("review_outcome")),
        research_coverage=_research_coverage_from_json(value.get("research_coverage")),
        model_diagnostics=_model_diagnostics_from_json(value.get("model_diagnostics")),
        tomorrow_probability=_optional_number(value.get("tomorrow_probability")),
        d25_probability=_optional_number(value.get("d25_probability")),
        downside_probability=_optional_number(value.get("downside_probability")),
        neutral_probability=_optional_number(value.get("neutral_probability")),
    )


def _downside_from_json(raw: object) -> FreezeDownside | None:
    if raw is None:
        return None
    value = _object(raw, "freeze downside", required=_DOWNSIDE_FIELDS)
    status = _text(value, "status")
    if status not in {"pass", "observe"}:
        raise ValueError("freeze downside status is invalid")
    return FreezeDownside(
        cast(Literal["pass", "observe"], status),
        tuple(_strings(value.get("reasons"), "downside reasons")),
        _optional_number(value.get("atr20_pct")),
        _optional_number(value.get("intraday_reversal_atr")),
        _optional_number(value.get("historical_drawdown_pct")),
    )


def _research_coverage_from_json(raw: object) -> FreezeResearchCoverage | None:
    if raw is None:
        return None
    value = _object(raw, "freeze research coverage", required=_RESEARCH_FIELDS, optional=frozenset({"components"}))
    components = None
    if "components" in value:
        detail = _object(
            value["components"],
            "research components",
            required=frozenset({"financial", "announcements", "pledge", "unlock"}),
        )
        components = ResearchComponentCoverage(
            cast("ResearchComponentStatus", _text(detail, "financial")),
            cast("ResearchComponentStatus", _text(detail, "announcements")),
            cast("ResearchComponentStatus", _text(detail, "pledge")),
            cast("ResearchComponentStatus", _text(detail, "unlock")),
        )
    return FreezeResearchCoverage(
        _integer(value, "evidence_count"),
        _integer(value, "structured_risk_fact_count"),
        _boolean(value, "review_eligible"),
        components,
    )


def _risk_detail_from_json(raw: object) -> FreezeRiskDisclosure:
    value = _object(raw, "freeze risk detail", required=frozenset({"risk_code", "origin", "veto_applied"}))
    return FreezeRiskDisclosure(
        _text(value, "risk_code"),
        cast(Literal["local", "deepseek"], _text(value, "origin")),
        _boolean(value, "veto_applied"),
    )


def _model_diagnostics_from_json(raw: object) -> FreezeModelDiagnostics | None:
    if raw is None:
        return None
    value = _object(
        raw,
        "freeze model diagnostics",
        required=_MODEL_DIAGNOSTIC_FIELDS,
        optional=_MODEL_DIAGNOSTIC_OPTIONAL_FIELDS,
    )
    return FreezeModelDiagnostics(
        _number(value, "signal_score"),
        _number(value, "predicted_excess_return_pct"),
        _number(value, "estimated_cost_pct"),
        _number(value, "predicted_net_excess_pct"),
        _optional_number(value.get("model_disagreement_pct")),
        _optional_number(value.get("target_probability")),
    )


def DecodeSelectionDiagnostics(raw: object) -> SelectionDiagnostics | None:
    if raw is None:
        return None
    value = _object(
        raw,
        "selection diagnostics",
        required=_SELECTION_FIELDS,
        optional=_SELECTION_OPTIONAL_FIELDS,
    )
    return SelectionDiagnostics(
        _optional_number(value.get("maximum_final_score")),
        _number(value, "executable_threshold"),
        _number(value, "observation_floor"),
        _integer(value, "executable_limit"),
        _integer(value, "observation_limit"),
        _integer(value, "selected_executable_count"),
        _integer(value, "selected_observation_count"),
        _integer(value, "review_candidate_count"),
        _optional_text(value.get("empty_reason")),
        _optional_integer(value.get("evaluated_count"), "evaluated_count"),
        quality_counts=_count_pairs(value["quality_counts"], "quality_counts") if "quality_counts" in value else (),
    )


def DecodeFreezePipeline(raw: object) -> HistoricalPipelineAudit | None:
    if raw is None:
        return None
    value = _object(
        raw, "recommendation pipeline", required=_PIPELINE_FIELDS, optional=frozenset({"stage_snapshots", "elapsed_ms"})
    )
    stages = []
    for raw_stage in _list(value.get("stages"), "pipeline stages"):
        stage = _object(raw_stage, "pipeline stage", required=_PIPELINE_STAGE_FIELDS)
        ranges = tuple(
            HistoricalMetricRange(
                _text(item, "metric"),
                _number(item, "minimum"),
                _number(item, "maximum"),
            )
            for item in (
                _object(raw_range, "pipeline metric range", required=_PIPELINE_RANGE_FIELDS)
                for raw_range in _list(stage.get("metric_ranges"), "pipeline metric ranges")
            )
        )
        facets = tuple(
            HistoricalFacet(
                _text(item, "key"),
                _integer(item, "count"),
                _optional_integer(item.get("total"), "pipeline facet total"),
            )
            for item in (
                _object(raw_facet, "pipeline facet", required=_PIPELINE_FACET_FIELDS)
                for raw_facet in _list(stage.get("facets"), "pipeline facets")
            )
        )
        reasons = tuple(
            HistoricalReasonCount(_text(item, "reason"), _integer(item, "count"))
            for item in (
                _object(raw_reason, "pipeline reason", required=_PIPELINE_REASON_FIELDS)
                for raw_reason in _list(stage.get("reason_counts"), "pipeline reasons")
            )
        )
        stages.append(
            HistoricalStageStatus(
                _text(stage, "key"),
                _text(stage, "state"),
                _optional_integer(stage.get("input_count"), "pipeline input count"),
                _optional_integer(stage.get("output_count"), "pipeline output count"),
                ranges,
                _optional_number(stage.get("threshold")),
                facets,
                reasons,
            )
        )
    return HistoricalPipelineAudit(
        _text(value, "current_stage"),
        tuple(stages),
        tuple(_snapshot_from_json(item) for item in _list(value.get("stage_snapshots", []), "stage snapshots")),
        _optional_integer(value.get("elapsed_ms"), "pipeline elapsed time"),
    )


def _snapshot_from_json(raw: object) -> HistoricalStageSnapshot:
    value = _object(
        raw,
        "stage snapshot",
        optional=frozenset({"not_selected_count", "operation_durations"}),
        required=frozenset(
            {
                "stage",
                "stage_order",
                "input_batch_id",
                "output_batch_id",
                "as_of",
                "state",
                "input_count",
                "output_count",
                "rejected_count",
                "pending_count",
                "failed_count",
                "reasons",
                "source_health",
                "latency_ms",
                "degraded",
            }
        ),
    )
    health = _object(
        value.get("source_health"),
        "source health",
        required=frozenset({"state", "source_count", "healthy_source_count", "latest_success_at", "age_seconds"}),
    )
    success = _optional_text(health.get("latest_success_at"))
    reasons = tuple(
        HistoricalStageReason(
            _text(item, "code"),
            _text(item, "label"),
            _integer(item, "count"),
            HistoricalSeverity(_text(item, "severity")),
        )
        for item in (
            _object(reason, "stage reason", required=frozenset({"code", "label", "count", "severity"}))
            for reason in _list(value.get("reasons"), "stage reasons")
        )
    )
    return HistoricalStageSnapshot(
        HistoricalPipelineStage(_text(value, "stage")),
        _integer(value, "stage_order"),
        _text(value, "input_batch_id"),
        _text(value, "output_batch_id"),
        _shanghai_datetime(_text(value, "as_of")),
        HistoricalStageState(_text(value, "state")),
        _integer(value, "input_count"),
        _integer(value, "output_count"),
        _integer(value, "rejected_count"),
        _integer(value, "pending_count"),
        _integer(value, "failed_count"),
        reasons,
        HistoricalSourceHealth(
            HistoricalSourceState(_text(health, "state")),
            _integer(health, "source_count"),
            _integer(health, "healthy_source_count"),
            _shanghai_datetime(success) if success is not None else None,
            _optional_number(health.get("age_seconds")),
        ),
        _optional_integer(value.get("latency_ms"), "latency_ms"),
        _boolean(value, "degraded"),
        _optional_integer(value.get("not_selected_count"), "not_selected_count"),
        tuple(
            (_text(item, "operation"), _optional_integer(item.get("duration_ms"), "operation duration"))
            for item in (
                _object(raw, "operation timing", required=frozenset({"operation", "duration_ms"}))
                for raw in _list(value.get("operation_durations", []), "operation durations")
            )
        ),
    )


def _freeze_quote_from_json(raw: object) -> FreezeQuote | None:
    if raw is None:
        return None
    value = _object(raw, "freeze quote", required=_QUOTE_FIELDS)
    return FreezeQuote(
        code=_text(value, "code"),
        price=_number(value, "price"),
        pct_change=_optional_number(value.get("pct_change")),
        amount=_optional_number(value.get("amount")),
        turnover_rate=_optional_number(value.get("turnover_rate")),
        market_cap=_optional_number(value.get("market_cap")),
        source=_text(value, "source"),
        source_time=_shanghai_datetime(_text(value, "source_time")),
        data_version=_text(value, "data_version"),
    )


class FreezePayloadFieldsError(ValueError):
    """The field set differs from the current freeze contract."""


def _object(
    raw: object,
    label: str,
    *,
    required: frozenset[str],
    optional: frozenset[str] = frozenset(),
) -> dict[str, object]:
    if not isinstance(raw, dict) or any(not isinstance(key, str) for key in raw):
        raise ValueError(f"{label} must be an object")
    value = cast(dict[str, object], raw)
    keys = set(value)
    missing = required - keys
    unknown = keys - required - optional
    if missing:
        raise FreezePayloadFieldsError(f"{label} is missing fields: {', '.join(sorted(missing))}")
    if unknown:
        raise FreezePayloadFieldsError(f"{label} has unknown fields: {', '.join(sorted(unknown))}")
    return value


def _list(raw: object, label: str) -> list[object]:
    sequence = AsSequence(raw)
    if sequence is None:
        raise ValueError(f"{label} must be a list")
    return sequence


def _text(raw: dict[str, object], key: str) -> str:
    value = raw.get(key)
    if not isinstance(value, str) or not value:
        raise ValueError(f"{key} must be non-empty text")
    return value


def _optional_text(raw: object) -> str | None:
    if raw is None:
        return None
    if not isinstance(raw, str) or not raw:
        raise ValueError("optional text is invalid")
    return raw


def _integer(raw: dict[str, object], key: str) -> int:
    value = raw.get(key)
    if not isinstance(value, int) or isinstance(value, bool):
        raise ValueError(f"{key} must be an integer")
    return value


def _optional_integer(raw: object, label: str) -> int | None:
    if raw is None:
        return None
    if not isinstance(raw, int) or isinstance(raw, bool):
        raise ValueError(f"{label} must be an integer")
    return raw


def _optional_display_text(raw: object, label: str) -> str:
    if raw is None:
        return ""
    if not isinstance(raw, str):
        raise ValueError(f"{label} must be text")
    normalized = raw.strip()
    if len(normalized) > 120 or any(ord(character) < 32 for character in normalized):
        raise ValueError(f"{label} is invalid")
    return normalized


def _boolean(raw: dict[str, object], key: str) -> bool:
    value = raw.get(key)
    if not isinstance(value, bool):
        raise ValueError(f"{key} must be a boolean")
    return value


def _number(raw: dict[str, object], key: str) -> float:
    value = raw.get(key)
    if not isinstance(value, (int, float)) or isinstance(value, bool):
        raise ValueError(f"{key} must be a number")
    return float(value)


def _optional_number(raw: object) -> float | None:
    if raw is None:
        return None
    if not isinstance(raw, (int, float)) or isinstance(raw, bool):
        raise ValueError("optional number is invalid")
    return float(raw)


def _strings(raw: object, label: str) -> list[str]:
    values = _list(raw, label)
    if any(not isinstance(value, str) for value in values):
        raise ValueError(f"{label} must contain text")
    return cast(list[str], values)


def _pairs(raw: object, label: str) -> tuple[tuple[str, str], ...]:
    pairs: list[tuple[str, str]] = []
    for item in _list(raw, label):
        values = _list(item, label)
        if len(values) != 2 or any(not isinstance(value, str) for value in values):
            raise ValueError(f"{label} entries are invalid")
        pairs.append((cast(str, values[0]), cast(str, values[1])))
    return tuple(pairs)


def _count_pairs(raw: object, label: str = "filter_aggregates") -> tuple[tuple[str, int], ...]:
    pairs: list[tuple[str, int]] = []
    for item in _list(raw, label):
        values = _list(item, label)
        if (
            len(values) != 2
            or not isinstance(values[0], str)
            or not isinstance(values[1], int)
            or isinstance(values[1], bool)
        ):
            raise ValueError(f"{label} entries are invalid")
        pairs.append((values[0], values[1]))
    return tuple(pairs)


def _score_pairs(raw: object) -> tuple[tuple[str, float | None], ...]:
    pairs: list[tuple[str, float | None]] = []
    for item in _list(raw, "score_components"):
        values = _list(item, "score component")
        if len(values) != 2 or not isinstance(values[0], str):
            raise ValueError("score component entries are invalid")
        pairs.append((values[0], _optional_number(values[1])))
    return tuple(pairs)


def _shanghai_datetime(value: str) -> datetime:
    parsed = datetime.fromisoformat(value)
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise ValueError("persisted datetime must be timezone-aware")
    return parsed.astimezone(_SHANGHAI)


__all__ = ["CommittedRecordBytes", "CommittedRecordFromBytes", "FreezePayloadFieldsError"]
