"""Reproduce local selections from sealed signal-time evidence without reading returns."""

from __future__ import annotations

import hashlib
import sqlite3
from collections.abc import Callable, Mapping
from dataclasses import dataclass, replace
from datetime import date
from pathlib import Path

from trader.infra.regular_file import ReadRegularFile
from trader.infra.serialization.canonical_codec import CanonicalDigest
from trader.infra.settings.data_paths import DataPaths
from trader.infra.settings.parser import RequireExactKeys, Text
from trader.infra.sqlite_policy import SQLiteIoPolicy
from trader.recommendation.application.pipeline.final_selection.company_replay import (
    CompanyReplayInputs, CompanyReplayResult, CompanyReplayRow, ProjectCompanyReplayDecision, ReplayCompanyDecisions,
)
from trader.recommendation.application.pipeline.final_selection.freeze_projection import BuildScoredLocal, ScoredLocalProjection
from trader.recommendation.domain.outcomes.prediction_target import PredictionTarget
from trader.recommendation.domain.publication.freeze_identity import VisibleScoredSeats
from trader.recommendation.domain.publication.model_use import PredictionDates
from trader.recommendation.domain.publication.models import Strategy
from trader.recommendation.infra.persistence.replay_capture import ReadReplayCapture
from trader.recommendation.infra.scoring.company_replay_publications import BuildCompanyReplayPublications
from trader.recommendation.infra.scoring.company_replay_runtime import BuildCompanyReplayRuntime
from trader.training.application.company_replay import CompanyReplayInputAudit, ReplaySeatChange
from trader.training.application.research_audit import HistoricalResearchAudit, PrepareResearchAuditInput, ReplayCapture
from trader.training.application.terminal_holdout_execution import ResearchCancelledError
from trader.training.infra.research.baseline_freezes import CheckedBaselineFreeze
from trader.training.infra.research.company_replay_freezes import ReadReplayBaseline
from trader.training.infra.research.company_replay_reference import VerifyReplayReference


@dataclass(frozen=True, slots=True)
class BlindDecisions:
    result: CompanyReplayResult
    benchmark_codes: tuple[str, ...]
    entry_quotes: tuple[tuple[str, float | None], ...]
    changes: tuple[ReplaySeatChange, ...]


class ReplayProofUnavailable(ValueError):
    """Safe stage identifier, never the content of vendor exceptions."""


def ReproduceCompanyReplay(
    root: Path, target: PredictionTarget, admission: CompanyReplayInputAudit, receipt: Mapping[str, object],
    horizons: tuple[date, ...], *, sqlite_policy: SQLiteIoPolicy, cancel_requested: Callable[[], bool],
) -> BlindDecisions:
    def check() -> None:
        if cancel_requested():
            raise ResearchCancelledError("research_cancelled")

    day, profile = admission.trade_date, admission.profile
    directory = root / "inputs" / day.isoformat()
    stage = "replay_receipt_mismatch"
    try:
        check()
        RequireExactKeys(receipt, {
            "trade_date", "record_sha256", "local_event_sha256", "capture_sha256",
            "candidate_adoption_sha256", "benchmark_sha256",
        }, "replay_session")
        if (
            directory.absolute() != directory.resolve(strict=True)
            or Text(receipt, "trade_date") != day.isoformat()
            or Text(receipt, "record_sha256") != admission.record_hash
            or Text(receipt, "local_event_sha256") != admission.local_event_hash
            or Text(receipt, "capture_sha256") != admission.replay_digest
        ):
            raise ValueError(stage)
        stage = "replay_freeze_changed"
        checked, local = ReadReplayBaseline(root, target, admission, sqlite_policy=sqlite_policy)
        freeze = checked.record.freeze
        use = freeze.model_use
        if use is None or use.model_hash != admission.model_hash:
            raise ValueError(stage)
        stage = "replay_capture_unavailable"
        if not admission.replay_digest:
            raise ValueError(stage)
        source = ReadReplayCapture(DataPaths(root).research(profile), day, admission.replay_digest)
        native, company = source.native, source.company
        if (
            native.input_version != local.input_version or native.config_version != freeze.config_version
            or native.evaluated_at != local.input_observed_at or native.strategy is not target.strategy
            or source.reference_identity is None or company is None
        ):
            raise ValueError(stage)
        stage = "replay_quote_evidence_mismatch"
        _verify_quotes(source, check)
        stage = "replay_reference_mismatch"
        calendar = VerifyReplayReference(
            directory, native, source.discovery_at, source.reference_identity,
            sqlite_policy=sqlite_policy, cancel_requested=cancel_requested,
        )
        position = calendar.index(day)
        if (
            calendar[position + 1:position + 1 + len(horizons)] != horizons
            or PredictionDates(native.strategy, day, calendar) != use.prediction_dates
            or not use.prediction_dates
        ):
            raise ValueError(stage)
        stage = "replay_model_or_configuration_mismatch"
        config = directory / "config" / "runtime.json"
        policy, runtime = BuildCompanyReplayRuntime(
            directory / "models", config, native, profile, target, use, source.discovery_at, source.discovery_version,
            cancel_requested=cancel_requested,
        )
        check()
        stage = "replay_company_evidence_mismatch"
        adoption = directory / "candidate" / "adoption.json"
        adoption_bytes = ReadRegularFile(adoption, maximum_bytes=4096)
        if hashlib.sha256(adoption_bytes).hexdigest() != Text(receipt, "candidate_adoption_sha256"):
            raise ValueError(stage)
        candidate, original_pub, variant_pub = BuildCompanyReplayPublications(
            directory, native, policy, source.discovery_at, observed_at=company.observed_at, adopted_at=company.adopted_at,
            config_path=config, open_dates=calendar, sqlite_policy=sqlite_policy, cancel_requested=cancel_requested,
        )
        if original_pub.identity != company.publication or ReadRegularFile(adoption, maximum_bytes=4096) != adoption_bytes:
            raise ValueError(stage)
        check()
        stage = "replay_baseline_population_or_seats_mismatch"
        projection = BuildScoredLocal(native, policy, sequence=source.sequence, runtime=runtime)
        _compare_baseline(projection, local, checked)
        stage = "replay_benchmark_mismatch"
        benchmark = tuple(row.code for row in local.passed_candidates)
        if (
            not benchmark or CanonicalDigest(benchmark) != admission.benchmark_sha256
            or admission.benchmark_sha256 != Text(receipt, "benchmark_sha256")
        ):
            raise ValueError(stage)
        check()
        stage = "replay_company_decisions_unavailable"
        result = ReplayCompanyDecisions(
            CompanyReplayInputs(
                native, candidate, original_pub, variant_pub, ProjectCompanyReplayDecision(projection),
                require_complete_quotes=True,
            ), policy, runtime=runtime,
        )
        if native.strategy is Strategy.TOMORROW and (
            result.arms[0].decision != result.arms[2].decision or result.arms[1].decision != result.arms[3].decision
        ):
            raise ValueError(stage)
        check()
        return BlindDecisions(
            result, benchmark, tuple((item.code, item.features.quote.price) for item in projection.selection.evaluations),
            _changes(result),
        )
    except InterruptedError:
        raise
    except (OSError, sqlite3.Error, ValueError, TypeError, RuntimeError, OverflowError) as exc:
        if isinstance(exc, ValueError) and str(exc) == "company_replay_directed_input_missing":
            stage = "replay_directed_input_missing"
        raise ReplayProofUnavailable(stage) from exc


def _verify_quotes(source: ReplayCapture, check: Callable[[], None]) -> None:
    native = source.native
    if set(native.requested_codes) != {row.quote.code for row in native.candidate_features}:
        raise ValueError("company_replay_directed_input_missing")
    for original, features, cutoff, market in (
        (source.market_quotes, native.market_features, source.discovery_at, True),
        (source.directed_quotes, native.candidate_features, native.evaluated_at, False),
    ):
        quotes = {quote.code: quote for quote in original}
        if len(quotes) != len(original) or any(
            not quote.source_time <= quote.received_time <= cutoff for quote in original
        ):
            raise ValueError("replay_duplicate_or_late_quote")
        refreshed = {"intraday_data_degraded"}
        before_assembly = market or native.phase == "close_fallback"
        if before_assembly:
            refreshed.update(("history_data_degraded", "research_data_degraded"))
        for row in features:
            check()
            scored = row.quote
            received = quotes.get(scored.code)
            if received is None:
                raise ValueError("replay_market_input_missing" if market else "company_replay_directed_input_missing")
            # Assembly adds industry labels and refreshes the applicable data quality flags.
            if (
                not (set(received.execution_restrictions) - refreshed).issubset(scored.execution_restrictions)
                or replace(
                    received, industry=scored.industry if before_assembly else received.industry,
                    execution_restrictions=scored.execution_restrictions,
                ) != scored
            ):
                raise ValueError("replay_quote_row_mismatch")


def _compare_baseline(
    projection: ScoredLocalProjection, local: HistoricalResearchAudit, checked: CheckedBaselineFreeze,
) -> None:
    rebuilt = PrepareResearchAuditInput(projection)
    actual = projection.local
    versions = dict(checked.record.freeze.input_versions)
    if (
        not projection.input_quality.publishable or not projection.production_authority
        or rebuilt.population != local.point_in_time_population
        or tuple(sorted(rebuilt.passed_candidates, key=lambda item: item.code)) != local.passed_candidates
        or tuple(sorted(rebuilt.hard_filter_aggregates)) != local.hard_filter_aggregates
        or rebuilt.production_local.candidates != local.production_local.candidates
        or projection.score_model_version != versions.get("score_model")
        or projection.rank_population_version != versions.get("rank_population")
        or actual.strategy_version != checked.record.freeze.strategy_version
    ):
        raise ValueError("replay_population_mismatch")
    seats = VisibleScoredSeats(actual)
    if len(seats) != len(checked.seats) or any(
        (item.code, item.rank, item.action, item.reason, item.local_score, item.quote, item.tomorrow_probability, item.d25_probability)
        != (saved.code, saved.rank, saved.action, saved.reason, saved.local_score, saved.quote, saved.tomorrow_probability, saved.d25_probability)
        for item, saved in zip(seats, checked.seats, strict=True)
    ):
        raise ValueError("replay_formal_seats_mismatch")


def _reasons(row: CompanyReplayRow) -> tuple[str, ...]:
    return tuple(reason for reason in (
        *row.filter_reasons, *row.optional_flags, row.selection_reason, row.model_gate_reason, row.action_reason,
    ) if reason)


def _changes(result: CompanyReplayResult) -> tuple[ReplaySeatChange, ...]:
    baseline = {row.code: row for row in result.arms[0].decision.rows}
    changes = []
    for arm in result.arms[1:]:
        rows = {row.code: row for row in arm.decision.rows}
        if rows.keys() != baseline.keys():
            raise ValueError("replay_overlay_population_mismatch")
        for code in sorted(rows):
            before, after = baseline[code], rows[code]
            if before.rank is None and after.rank is None:
                continue
            if (before.rank, before.action, before.action_reason) == (after.rank, after.action, after.action_reason):
                continue
            changes.append(ReplaySeatChange(
                arm.name, code, before.rank, after.rank,
                before.action.value if before.action else None, after.action.value if after.action else None,
                _reasons(before), _reasons(after),
            ))
    return tuple(changes)
