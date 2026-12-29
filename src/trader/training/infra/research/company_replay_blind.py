"""Reproduce local selections from sealed signal-time evidence without reading returns."""

from __future__ import annotations

import hashlib
import sqlite3
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import date, datetime, time
from pathlib import Path
from zoneinfo import ZoneInfo

from trader.infra.regular_file import ReadRegularFile
from trader.infra.serialization.canonical_codec import CanonicalDigest
from trader.infra.settings.data_paths import DataPaths
from trader.infra.settings.parser import RequireExactKeys, Text
from trader.infra.sqlite_policy import SQLiteIoPolicy
from trader.recommendation.application.pipeline.final_selection.company_replay import (
    CompanyReplayInputs,
    CompanyReplayResult,
    CompanyReplayRow,
    ProjectCompanyReplayDecision,
    ReplayCompanyDecisions,
)
from trader.recommendation.application.pipeline.final_selection.freeze_projection import (
    BuildScoredLocal,
    ScoredLocalProjection,
)
from trader.recommendation.domain.outcomes.prediction_target import PredictionTarget
from trader.recommendation.domain.publication.freeze_identity import VisibleScoredSeats
from trader.recommendation.domain.publication.model_use import PredictionDates
from trader.recommendation.domain.publication.models import Strategy
from trader.recommendation.infra.scoring.company_replay_publications import BuildCompanyReplayPublications
from trader.recommendation.infra.scoring.company_replay_runtime import BuildCompanyReplayRuntime
from trader.training.application.company_replay import CompanyReplayInputAudit, ReplaySeatChange
from trader.training.application.daily_predictions import PredictionGroup
from trader.training.application.freeze_selection_audit import ReviewFrozenSelection
from trader.training.application.research_audit import HistoricalResearchAudit, PrepareResearchAuditInput
from trader.training.application.terminal_holdout_execution import ResearchCancelledError
from trader.training.domain.evaluation.company_replay import ReplaySignal
from trader.training.infra.research.baseline_freezes import CheckedBaselineFreeze
from trader.training.infra.research.company_replay_freezes import ReadReplayBaseline
from trader.training.infra.research.company_replay_quotes import (
    InspectReplayQuotes,
    ReadBoundReplayCapture,
    ReplayQuoteError,
)
from trader.training.infra.research.company_replay_reference import VerifyReplayReference


@dataclass(frozen=True, slots=True)
class BlindDecisions:
    result: CompanyReplayResult
    benchmark_codes: tuple[str, ...]
    signals: tuple[ReplaySignal, ...]
    changes: tuple[ReplaySeatChange, ...]
    prediction_dates: tuple[date, ...] = ()
    calendar_window: tuple[date, ...] = ()


class ReplayProofUnavailable(ValueError):
    """Safe stage identifier, never the content of vendor exceptions."""


def ReproduceCompanyReplay(
    root: Path, target: PredictionTarget, admission: CompanyReplayInputAudit, receipt: Mapping[str, object],
    horizons: tuple[date, ...] | None, *, sqlite_policy: SQLiteIoPolicy, cancel_requested: Callable[[], bool],
) -> BlindDecisions:
    try:
        RequireExactKeys(receipt, {
            "trade_date", "record_sha256", "local_event_sha256", "capture_sha256",
            "candidate_adoption_sha256", "benchmark_sha256",
        }, "replay_session")
        if (
            Text(receipt, "trade_date") != admission.trade_date.isoformat()
            or Text(receipt, "record_sha256") != admission.record_hash
            or Text(receipt, "local_event_sha256") != admission.local_event_hash
            or Text(receipt, "capture_sha256") != admission.replay_digest
        ):
            raise ValueError("replay_receipt_mismatch")
        adoption_digest = Text(receipt, "candidate_adoption_sha256")
        benchmark_digest = Text(receipt, "benchmark_sha256")
    except (ValueError, TypeError) as exc:
        raise ReplayProofUnavailable("replay_receipt_mismatch") from exc
    if benchmark_digest != admission.benchmark_sha256:
        raise ReplayProofUnavailable("replay_benchmark_mismatch")
    return _reconstruct(
        root, target, admission, adoption_digest, inputs_root=root, horizons=horizons, fallback_only=False,
        sqlite_policy=sqlite_policy, cancel_requested=cancel_requested,
    )


def ReproduceActualFallback(
    root: Path,
    target: PredictionTarget,
    audit: CompanyReplayInputAudit,
    adoption_sha256: str,
    *,
    inputs_root: Path,
    group: PredictionGroup | None,
    sqlite_policy: SQLiteIoPolicy,
    cancel_requested: Callable[[], bool],
) -> BlindDecisions:
    """Reconstruct a saved fallback without using a research plan, horizons or outcomes."""
    if audit.commit_kind != "close_fallback":
        raise ReplayProofUnavailable("fallback_record_required")
    if audit.replay_issue:
        raise ReplayProofUnavailable(audit.replay_issue)
    if audit.replay_quotes is None or audit.input_observed_at is None:
        raise ReplayProofUnavailable("fallback_inputs_unavailable")
    if audit.replay_quotes.provisional_market_features:
        raise ReplayProofUnavailable("fallback_market_quote_provisional")
    # Only the quote and feature clocks can advance. The original strict gaps stay in the report.
    allowed = {
        "input_time_mismatch", "features_after_close", "quotes_after_close", "quotes_received_after_close",
        "research_d25_raw_rank_unavailable",
    }
    if set(audit.failure_reasons) - allowed or set(audit.model_evidence_gaps) - {"model_quote_after_close"}:
        raise ReplayProofUnavailable("fallback_input_conflict")
    proof = _reconstruct(
        root, target, audit, adoption_sha256, inputs_root=inputs_root, horizons=(), fallback_only=True, group=group,
        sqlite_policy=sqlite_policy, cancel_requested=cancel_requested,
    )
    result = proof.result
    if (
        result.trade_date != audit.trade_date or result.evaluated_at != audit.input_observed_at
        or result.model_identity != audit.model_hash or result.profile != audit.profile
        or result.strategy is not target.strategy or result.prediction_target_bps != target.threshold_bps
    ):
        raise ReplayProofUnavailable("fallback_decision_mismatch")
    return proof


def _reconstruct(
    root: Path,
    target: PredictionTarget,
    admission: CompanyReplayInputAudit,
    adoption_digest: str,
    *,
    inputs_root: Path,
    group: PredictionGroup | None = None,
    horizons: tuple[date, ...] | None,
    fallback_only: bool,
    sqlite_policy: SQLiteIoPolicy,
    cancel_requested: Callable[[], bool],
) -> BlindDecisions:
    def check() -> None:
        if cancel_requested():
            raise ResearchCancelledError("research_cancelled")

    day, profile = admission.trade_date, admission.profile
    directory = inputs_root / "inputs" / day.isoformat()
    stage = "replay_receipt_mismatch"
    try:
        check()
        if directory.absolute() != directory.resolve(strict=True):
            raise ValueError(stage)
        stage = "replay_freeze_changed"
        checked, local = ReadReplayBaseline(root, target, admission, sqlite_policy=sqlite_policy)
        fallback_record = checked.record if fallback_only else None
        freeze = checked.record.freeze
        use = freeze.model_use
        if use is None or use.model_hash != admission.model_hash:
            raise ValueError(stage)
        stage = "replay_capture_unavailable"
        if not admission.replay_digest:
            raise ValueError(stage)
        source = ReadBoundReplayCapture(
            DataPaths(root).research(profile),
            admission.replay_digest,
            checked,
            local,
            check,
        )
        native, company = source.native, source.company
        if source.reference_identity is None or company is None:
            raise ValueError(stage)
        if not fallback_only:
            close = datetime.combine(day, time(15), ZoneInfo("Asia/Shanghai"))
            if (
                checked.record.commit_kind != "scheduled" or checked.record.committed_at != close
                or freeze.observed_at != close or native.phase == "close_fallback"
            ):
                raise ReplayQuoteError("scheduled_freeze_time_mismatch")
            # The attachment is authoritative even if the caller supplied a clean audit.
            if InspectReplayQuotes(source, close).provisional_market_features:
                raise ReplayQuoteError("market_close_quote_provisional")
        stage = "replay_reference_mismatch"
        if group is not None and source.reference_identity != group.session.reference_identity:
            raise ValueError(stage)
        calendar = VerifyReplayReference(
            directory, native, source.discovery_at, source.reference_identity,
            sqlite_policy=sqlite_policy, cancel_requested=cancel_requested, fallback_record=fallback_record,
        )
        position = calendar.index(day)
        size = 1 if target.strategy is Strategy.TOMORROW else 5
        window = calendar[position + 1:position + 1 + size]
        if (
            (not fallback_only and horizons is not None and window != horizons)
            or PredictionDates(native.strategy, day, calendar) != use.prediction_dates
            or not fallback_only and not use.prediction_dates
        ):
            raise ValueError(stage)
        stage = "replay_model_or_configuration_mismatch"
        config = directory / "config" / "runtime.json"
        policy, runtime = BuildCompanyReplayRuntime(
            directory / "models", config, native, profile, target, use, source.discovery_at, source.discovery_version,
            cancel_requested=cancel_requested, fallback_record=fallback_record,
            expected_publication=group.publication if group is not None else None,
        )
        check()
        stage = "replay_company_evidence_mismatch"
        adoption = directory / "candidate" / "adoption.json"
        adoption_bytes = ReadRegularFile(adoption, maximum_bytes=4096)
        if hashlib.sha256(adoption_bytes).hexdigest() != adoption_digest:
            raise ValueError(stage)
        candidate, original_pub, variant_pub = BuildCompanyReplayPublications(
            directory, native, policy, source.discovery_at, observed_at=company.observed_at, adopted_at=company.adopted_at,
            config_path=config, open_dates=calendar, sqlite_policy=sqlite_policy, cancel_requested=cancel_requested,
            fallback_record=fallback_record,
        )
        if original_pub.identity != company.publication or ReadRegularFile(adoption, maximum_bytes=4096) != adoption_bytes:
            raise ValueError(stage)
        if group is not None and (
            original_pub.identity != group.session.current_company or variant_pub.identity != group.session.candidate_company
        ):
            raise ValueError(stage)
        check()
        stage = "replay_baseline_population_or_seats_mismatch"
        projection = BuildScoredLocal(native, policy, sequence=source.sequence, runtime=runtime)
        _compare_baseline(projection, local, checked)
        signals = _baseline_signals(admission, checked, local, projection, native.evaluated_at)
        stage = "replay_benchmark_mismatch"
        benchmark = tuple(row.code for row in local.passed_candidates)
        # A verified all-rejected population can reproduce empty decisions, never a return benchmark.
        if (not benchmark and not fallback_only) or CanonicalDigest(benchmark) != admission.benchmark_sha256:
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
        return BlindDecisions(result, benchmark, signals, _changes(result), use.prediction_dates, window)
    except InterruptedError:
        raise
    except ReplayQuoteError as exc:
        raise ReplayProofUnavailable(str(exc)) from exc
    except (OSError, sqlite3.Error, ValueError, TypeError, RuntimeError, OverflowError) as exc:
        if isinstance(exc, ValueError) and str(exc) == "company_replay_directed_input_missing":
            stage = "replay_directed_input_missing"
        if isinstance(exc, ValueError) and str(exc) == "company_replay_risk_fact_after_cut":
            stage = "replay_risk_fact_after_cut"
        raise ReplayProofUnavailable(stage) from exc


def _baseline_signals(
    admission: CompanyReplayInputAudit, checked: CheckedBaselineFreeze, local: HistoricalResearchAudit,
    projection: ScoredLocalProjection, input_cut: datetime,
) -> tuple[ReplaySignal, ...]:
    # Only after _compare_baseline has verified the rerun, including V3's original tree order.
    review = ReviewFrozenSelection(
        local, checked.seats, profile=admission.profile, strategy=admission.strategy, include_rows=True,
        cutoff=input_cut,
        reproduced_d25_ranking=True,
    )
    if review.issues:
        raise ValueError("replay_selection_mismatch")
    # A stock outside the original six can enter any of the other arms.
    atr_by_code = {
        item.code: item.features.optional_value("atr20_pct") for item in projection.selection.evaluations
    }
    signals: list[ReplaySignal] = []
    for row in review.rows:
        observation = row.observation
        decision = observation.decision
        if decision is None:
            raise ValueError("replay_decision_missing")
        detail = None
        if row.seat is not None:
            detail = row.seat.action.value
        elif row.stage == "unscored" and row.candidate is not None:
            detail = row.candidate.preselection_status
        elif row.stage == "execution_gate":
            detail = decision.execution_gate
        signals.append(ReplaySignal(
            observation.code,
            decision.price,
            observation.quote_source_time,
            row.stage,
            detail,
            atr_by_code[observation.code],
            board=observation.board,
            industry=observation.industry,
            rank_before_board=row.rank_before_board,
            rank=row.seat.rank if row.seat else None,
            tied_for_seat=row.tied_for_seat,
            local_score=decision.local_score,
            ranking_score=decision.ranking_score,
            target_probability=decision.target_probability,
            filter_reasons=observation.filter_reasons,
            skip_reason=decision.skip_reason,
            action_reason=row.seat.reason if row.seat else None,
        ))
    return tuple(signals)


def _compare_baseline(
    projection: ScoredLocalProjection, local: HistoricalResearchAudit, checked: CheckedBaselineFreeze,
) -> None:
    rebuilt = PrepareResearchAuditInput(projection)
    actual = projection.local
    versions = dict(checked.record.freeze.input_versions)
    close_key = actual.prediction_close_key
    if (
        not projection.input_quality.publishable or not projection.production_authority
        or not close_key or not versions.get(close_key)
        or dict(actual.input_versions).get(close_key) != versions[close_key]
        or rebuilt.population != local.point_in_time_population
        or tuple(sorted(rebuilt.passed_candidates, key=lambda item: item.code)) != local.passed_candidates
        or tuple(sorted(rebuilt.hard_filter_aggregates)) != local.hard_filter_aggregates
        or rebuilt.production_local != local.production_local
        or projection.score_model_version != versions.get("score_model")
        or projection.rank_population_version != versions.get("rank_population")
        or actual.strategy_version != checked.record.freeze.strategy_version
    ):
        raise ValueError("replay_population_mismatch")
    seats = VisibleScoredSeats(actual)
    if len(seats) != len(checked.seats) or any(
        (item.code, item.rank, item.action, item.reason, item.local_score, item.quote, item.downside,
         item.tomorrow_probability, item.d25_probability)
        != (saved.code, saved.rank, saved.action, saved.reason, saved.local_score, saved.quote, saved.downside,
            saved.tomorrow_probability, saved.d25_probability)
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
