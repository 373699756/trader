"""Bind saved formal decisions to their own research population before any outcome read."""

import sqlite3
from collections.abc import Callable
from dataclasses import replace
from datetime import date, datetime
from hashlib import sha256
from pathlib import Path

from trader.infra.serialization.canonical_codec import CanonicalDigest
from trader.infra.settings.data_paths import DataPaths
from trader.infra.sqlite_policy import SQLiteIoPolicy
from trader.recommendation.application.pipeline.freeze_publish.freeze_events import (
    HistoricalFreezeCommitted,
    HistoricalFreezeObservation,
    ProjectCommittedFreezeItem,
)
from trader.recommendation.application.ports.freeze_records import FreezeRecordUnavailableError
from trader.recommendation.domain.outcomes.prediction_target import PredictionTarget
from trader.recommendation.domain.scoring.profile_identity import ScoringProfileId
from trader.recommendation.infra.persistence.freeze_trace_index import (
    ResearchTraceConflictError,
    SQLiteFreezeTraceIndex,
)
from trader.training.application.company_replay import CompanyReplayInputAudit
from trader.training.application.freeze_selection_audit import ReviewFrozenSelection
from trader.training.application.research_audit import (
    HasCompleteResearchEvidence,
    HistoricalResearchAudit,
    MatchesResearchAuditParent,
    ResearchPopulationAudit,
)
from trader.training.infra.research.baseline_freezes import BaselineFreezeReader, CheckedBaselineFreeze
from trader.training.infra.research.company_replay_history import ReplayDatabaseStamp
from trader.training.infra.research.company_replay_quotes import (
    InspectReplayQuotes,
    ReadBoundReplayCapture,
    ReplayQuoteError,
)


def _checked_signal_paths(root: Path, profile: ScoringProfileId, day: date) -> DataPaths:
    """Check both SQLite paths and their sidecars before opening either database."""
    paths = DataPaths(root)
    ReplayDatabaseStamp(paths.recommendation(profile) / "freeze.sqlite3")
    ReplayDatabaseStamp(paths.research(profile) / "traces" / f"{day.isoformat()}.sqlite3")
    return paths


def InspectCompanyReplayFreeze(
    root: Path, profile: ScoringProfileId, target: PredictionTarget, cutoff: datetime, *, sqlite_policy: SQLiteIoPolicy,
    include_rows: bool = False, check: Callable[[], None] = lambda: None,
) -> CompanyReplayInputAudit:
    day, strategy = cutoff.date(), target.strategy
    paths = _checked_signal_paths(root, profile, day)
    result = CompanyReplayInputAudit(day, profile, strategy, ())
    try:
        checked = BaselineFreezeReader(root, sqlite_policy=sqlite_policy).read_freeze(profile, strategy, target, day)
    except FreezeRecordUnavailableError:
        return replace(result, failure_reasons=("freeze_unavailable",))
    if isinstance(checked, str):
        return replace(result, failure_reasons=(checked,))
    record = checked.record
    freeze = record.freeze
    result = _formal_evidence(result, checked, cutoff)
    traces = SQLiteFreezeTraceIndex(paths.research(profile), sqlite_policy=sqlite_policy)
    try:
        observation = traces.get(freeze.version.removesuffix(":formal"), trade_date=day)
        if observation is None:
            return replace(result, failure_reasons=("research_trace_missing",))
        if not _matches_formal(checked, observation.event):
            return replace(result, failure_reasons=("research_trace_mismatch",))
        audit = observation.research_audit
        if not isinstance(audit, HistoricalResearchAudit):
            return replace(result, failure_reasons=("research_population_unavailable",))
        matched = _local_audit(observation, audit, traces)
    except InterruptedError:
        raise
    except ResearchTraceConflictError:
        return replace(result, failure_reasons=("research_trace_invalid",))
    except (OSError, sqlite3.Error):
        return replace(result, failure_reasons=("research_trace_unavailable",))
    if matched is None or not matched[1].point_in_time_population:
        return replace(result, failure_reasons=("research_population_unavailable",))
    source, local = matched
    population = local.point_in_time_population
    assert population is not None
    if (
        local.input_version != dict(freeze.input_versions)["native"]
        or len(population) != freeze.population_count
        or len(population) - len(local.passed_candidates) != freeze.rejected_count
    ):
        return replace(result, failure_reasons=("research_population_mismatch",))
    features = sum(item.feature_observed_at > cutoff for item in population)
    selection = ReviewFrozenSelection(
        local,
        checked.seats,
        profile=profile,
        strategy=strategy,
        cutoff=cutoff,
        include_rows=include_rows,
    )
    quotes = selection.selected_quotes.source_after_close + selection.unselected_quotes.source_after_close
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
    gaps.extend(_seat_gaps(checked, audit, population))
    gaps.extend(selection.issues)
    replay_quotes = None
    replay_issue = source.replay_issue
    if source.replay_digest is None:
        replay_issue = replay_issue or "replay_inputs_not_recorded"
    else:
        try:
            capture = ReadBoundReplayCapture(
                paths.research(profile),
                source.replay_digest,
                checked,
                local,
                check,
            )
        except ReplayQuoteError as exc:
            replay_issue = str(exc)
        else:
            replay_quotes = InspectReplayQuotes(capture, cutoff)
            if capture.reference_identity is None or capture.company is None:
                replay_issue = "replay_capture_metadata_missing"
    return replace(
        result, failure_reasons=tuple(gaps), input_observed_at=local.input_observed_at,
        population_count=len(population), population_hash=local.point_in_time_population_hash,
        rejected_count=freeze.rejected_count,
        selection=selection,
        local_event_hash=source.event_hash, replay_digest=source.replay_digest,
        benchmark_sha256=CanonicalDigest(tuple(item.code for item in local.passed_candidates)),
        replay_issue=replay_issue, replay_quotes=replay_quotes,
        features_after_close=features, quotes_after_close=quotes,
    )


def _formal_evidence(
    result: CompanyReplayInputAudit, checked: CheckedBaselineFreeze, cutoff: datetime,
) -> CompanyReplayInputAudit:
    record = checked.record
    freeze = record.freeze
    use = freeze.model_use
    missing = checked.probabilities.count(None)
    gaps = ["frozen_probability_missing"] if missing else []
    if record.commit_kind == "scheduled" and (freeze.observed_at != cutoff or record.committed_at != cutoff):
        gaps.append("scheduled_freeze_time_mismatch")
    if use is None:
        gaps.append("model_use_missing")
    else:
        if use.generated_at > record.committed_at:
            gaps.append("model_generated_after_commit")
        if use.quality.trained_at > cutoff or use.quality.source_cutoff > cutoff.date():
            gaps.append("future_training_evidence")
        if not use.quality.trained_at <= use.adopted_at <= use.generated_at:
            gaps.append("model_use_time_mismatch")
        if use.adopted_at > cutoff:
            gaps.append("model_adopted_after_close")
        if use.quote_as_of > cutoff:
            gaps.append("model_quote_after_close")
        if use.quote_as_of > use.generated_at or any(
            seat.quote is not None and seat.quote.source_time > use.quote_as_of for seat in checked.seats
        ):
            gaps.append("model_quote_time_mismatch")
    return replace(
        result, commit_kind=record.commit_kind, observed_at=freeze.observed_at, seats=len(checked.seats),
        committed_at=record.committed_at, freeze_hash=freeze.content_hash, record_hash=sha256(record.record_bytes).hexdigest(),
        model_hash=checked.model_identity, missing_probabilities=missing, model_evidence_gaps=tuple(gaps),
        prediction_dates=use.prediction_dates if use else None,
        model_trained_at=use.quality.trained_at if use else None,
        model_generated_at=use.generated_at if use else None,
        model_source_cutoff=use.quality.source_cutoff if use else None,
        model_adopted_at=use.adopted_at if use else None, model_quote_as_of=use.quote_as_of if use else None,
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
    observation: HistoricalFreezeObservation, audit: HistoricalResearchAudit, traces: SQLiteFreezeTraceIndex,
) -> tuple[HistoricalFreezeObservation, HistoricalResearchAudit] | None:
    event = observation.event
    if event.stage == "hybrid":
        if event.parent_version is None:
            return None
        parent = traces.get(event.parent_version, trade_date=event.trade_date)
        if parent is None or not isinstance(parent.research_audit, HistoricalResearchAudit):
            return None
        if not MatchesResearchAuditParent(audit, parent.research_audit):
            return None
        observation = parent
        audit = parent.research_audit
    return (observation, audit) if HasCompleteResearchEvidence(audit) else None


def ReadReplayBaseline(
    root: Path, target: PredictionTarget, admission: CompanyReplayInputAudit, *, sqlite_policy: SQLiteIoPolicy,
) -> tuple[CheckedBaselineFreeze, HistoricalResearchAudit]:
    """Pin the second read to the exact records that passed admission."""
    day, profile = admission.trade_date, admission.profile
    paths = _checked_signal_paths(root, profile, day)
    checked = BaselineFreezeReader(root, sqlite_policy=sqlite_policy).read_freeze(profile, target.strategy, target, day)
    if isinstance(checked, str) or sha256(checked.record.record_bytes).hexdigest() != admission.record_hash:
        raise ValueError("replay_formal_record_changed")
    traces = SQLiteFreezeTraceIndex(paths.research(profile), sqlite_policy=sqlite_policy)
    observation = traces.get(checked.record.freeze.version.removesuffix(":formal"), trade_date=day)
    if observation is None or not isinstance(observation.research_audit, HistoricalResearchAudit) or not _matches_formal(
        checked, observation.event,
    ):
        raise ValueError("replay_formal_trace_changed")
    matched = _local_audit(observation, observation.research_audit, traces)
    if matched is None or matched[0].event_hash != admission.local_event_hash or matched[0].replay_digest != admission.replay_digest:
        raise ValueError("replay_local_event_changed")
    return checked, matched[1]


def _seat_gaps(
    checked: CheckedBaselineFreeze, audit: HistoricalResearchAudit, population: tuple[ResearchPopulationAudit, ...],
) -> list[str]:
    # A hybrid's actions belong to its own shadow. Only the population comes from its local parent.
    shadow = sorted((item for item in audit.research_shadow.candidates if item.selected), key=lambda item: item.rank)
    gaps: list[str] = []
    if len(shadow) != len(checked.seats) or any(
        item.code != seat.code
        or item.rank != seat.rank
        or item.action != seat.action.value
        or item.local_score != seat.local_score
        or item.final_score != seat.final_score
        or item.components != seat.score_components
        or item.skip_reason != seat.reason
        for item, seat in zip(shadow, checked.seats, strict=True)
    ):
        gaps.append("research_shadow_seat_mismatch")

    # The recorded evaluations already include directed quotes for the scored candidates.
    by_code = {item.code: item for item in population}
    if any(seat.code not in by_code for seat in checked.seats):
        return [*gaps, "research_population_mismatch"]
    if any(by_code[seat.code].board != seat.board.value for seat in checked.seats):
        gaps.append("research_seat_board_mismatch")
    if any(
        seat.quote is None
        or by_code[seat.code].quote_source != seat.quote.source.strip()
        or by_code[seat.code].quote_source_time != seat.quote.source_time
        or by_code[seat.code].data_version != seat.quote.data_version
        for seat in checked.seats
    ):
        gaps.append("research_seat_quote_mismatch")
    return gaps


__all__ = ["InspectCompanyReplayFreeze", "ReadReplayBaseline"]
