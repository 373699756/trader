"""Bind saved formal decisions to their own research population before any outcome read."""

from dataclasses import replace
from datetime import datetime
from pathlib import Path
import sqlite3

from trader.infra.settings.data_paths import DataPaths
from trader.infra.sqlite_policy import SQLiteIoPolicy
from trader.recommendation.application.pipeline.freeze_publish.freeze_events import (
    HistoricalFreezeCommitted, HistoricalFreezeObservation, ProjectCommittedFreezeItem,
)
from trader.recommendation.application.ports.freeze_records import FreezeRecordUnavailableError
from trader.recommendation.domain.outcomes.prediction_target import PredictionTarget
from trader.recommendation.domain.scoring.profile_identity import ScoringProfileId
from trader.recommendation.infra.persistence.freeze_trace_index import ResearchTraceConflictError, SQLiteFreezeTraceIndex
from trader.training.application.company_replay import CompanyReplayInputAudit
from trader.training.application.research_audit import (
    HasCompleteResearchEvidence, HistoricalResearchAudit, MatchesResearchAuditParent,
)
from trader.training.infra.research.baseline_freezes import BaselineFreezeReader, CheckedBaselineFreeze


def InspectCompanyReplayFreeze(
    root: Path, profile: ScoringProfileId, target: PredictionTarget, cutoff: datetime, *, sqlite_policy: SQLiteIoPolicy,
) -> CompanyReplayInputAudit:
    day, strategy = cutoff.date(), target.strategy
    result = CompanyReplayInputAudit(day, profile, strategy, ())
    try:
        checked = BaselineFreezeReader(root, sqlite_policy=sqlite_policy).read_freeze(profile, strategy, target, day)
    except FreezeRecordUnavailableError:
        return replace(result, failure_reasons=("freeze_unavailable",))
    if isinstance(checked, str):
        return replace(result, failure_reasons=(checked,))
    record = checked.record
    freeze = record.freeze
    result = replace(result, commit_kind=record.commit_kind, observed_at=freeze.observed_at, seats=len(checked.seats))
    traces = SQLiteFreezeTraceIndex(DataPaths(root).research(profile), sqlite_policy=sqlite_policy)
    try:
        observation = traces.get(freeze.version.removesuffix(":formal"), trade_date=day)
        if observation is None:
            return replace(result, failure_reasons=("research_trace_missing",))
        if not _matches_formal(checked, observation.event):
            return replace(result, failure_reasons=("research_trace_mismatch",))
        local = _local_audit(observation, traces)
    except InterruptedError:
        raise
    except ResearchTraceConflictError:
        return replace(result, failure_reasons=("research_trace_invalid",))
    except (OSError, sqlite3.Error):
        return replace(result, failure_reasons=("research_trace_unavailable",))
    if local is None or not local.point_in_time_population:
        return replace(result, failure_reasons=("research_population_unavailable",))
    population = local.point_in_time_population
    if (
        local.input_version != dict(freeze.input_versions)["native"]
        or len(population) != freeze.population_count
        or len(population) - len(local.passed_candidates) != freeze.rejected_count
    ):
        return replace(result, failure_reasons=("research_population_mismatch",))
    features = sum(item.feature_observed_at > cutoff for item in population)
    quotes = sum(item.quote_source_time > cutoff for item in population)
    gaps: list[str] = []
    # A late formal publication is legal. Check the saved input's own clock.
    if local.input_observed_at != cutoff:
        gaps.append("input_time_mismatch")
    if features:
        gaps.append("features_after_close")
    if quotes:
        gaps.append("quotes_after_close")
    if any(fact.observed_at > cutoff for item in population for fact in item.external_risk_facts):
        gaps.append("risk_facts_after_close")
    return replace(
        result, failure_reasons=tuple(gaps), input_observed_at=local.input_observed_at,
        population_count=len(population), population_hash=local.point_in_time_population_hash,
        features_after_close=features, quotes_after_close=quotes,
    )


def _matches_formal(checked: CheckedBaselineFreeze, event: HistoricalFreezeCommitted) -> bool:
    record = checked.record
    freeze = record.freeze
    versions = event.input_versions
    if record.commit_kind == "close_fallback":
        close = dict(freeze.input_versions)[f"{freeze.strategy.value}_close_evidence"]
        versions = (*versions, ("official_close", close))
    elif record.commit_kind != "scheduled":
        return False
    selected = sorted((item for item in event.items if item.selected), key=lambda item: item.rank)
    return (
        freeze.version == f"{event.freeze_version}:formal"
        and event.event_id == f"freeze-committed:{event.freeze_version}"
        and event.strategy is freeze.strategy and event.trade_date == freeze.trade_date
        and event.observed_at == freeze.observed_at and event.stage == freeze.stage
        and event.parent_version == freeze.parent_version
        and event.config_version == freeze.config_version and event.strategy_version == freeze.strategy_version
        and event.filter_aggregates == freeze.filter_aggregates
        and tuple(sorted(versions)) == freeze.input_versions
        and tuple(selected) == tuple(ProjectCommittedFreezeItem(item) for item in checked.seats)
    )


def _local_audit(
    observation: HistoricalFreezeObservation, traces: SQLiteFreezeTraceIndex,
) -> HistoricalResearchAudit | None:
    event, audit = observation.event, observation.research_audit
    if not isinstance(audit, HistoricalResearchAudit):
        return None
    audited = sorted((item.rank, item.code) for item in audit.research_shadow.candidates if item.selected)
    if audited != sorted((item.rank, item.code) for item in event.items if item.selected):
        return None
    if event.stage == "hybrid":
        if event.parent_version is None:
            return None
        parent = traces.get(event.parent_version, trade_date=event.trade_date)
        if parent is None or not isinstance(parent.research_audit, HistoricalResearchAudit):
            return None
        if not MatchesResearchAuditParent(audit, parent.research_audit):
            return None
        audit = parent.research_audit
    return audit if HasCompleteResearchEvidence(audit) else None


__all__ = ["InspectCompanyReplayFreeze"]
