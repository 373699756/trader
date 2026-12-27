"""Read admitted company-replay evidence and compute descriptive pairs only."""

from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import date, datetime
from typing import Literal, Protocol

from trader.recommendation.domain.outcomes.prediction_target import PredictionTarget, PredictionTargets
from trader.recommendation.domain.publication.models import Strategy
from trader.recommendation.domain.scoring.profile_identity import SCORING_PROFILE_IDS, ScoringProfileId
from trader.training.application.freeze_selection_audit import FrozenSelectionReview, QuoteTiming
from trader.training.domain.evaluation.company_replay import (
    CompanyReplayDay,
    CompanyReplayMetrics,
    CompanyReplaySelection,
    EvaluateCompanyReplay,
)

CompanyReplayEvidenceKind = Literal["fixture", "point_in_time"]


class CompanyCaptureError(ValueError):
    """A capture failure with a public reason code, without paths or external input."""


@dataclass(frozen=True)
class CompanyCaptureReport:
    """A candidate was adopted in the isolated projection. No outcomes have been opened."""

    trade_date: date
    observed_at: datetime
    adopted_at: datetime
    publication: str
    candidate_adoption_sha256: str
    population_count: int


@dataclass(frozen=True)
class CompanyReplayReadiness:
    evidence_kind: CompanyReplayEvidenceKind | None
    profile: ScoringProfileId | None
    target: PredictionTarget | None
    failure_reasons: tuple[str, ...]
    plan_sha256: str | None = None
    trade_dates: tuple[date, ...] = ()


@dataclass(frozen=True, slots=True)
class ReplayQuoteAudit:
    """Original supplier batches verified against the initial and directed feature inputs."""

    discovery_at: datetime
    market: QuoteTiming
    directed: QuoteTiming
    provisional_market_features: int


@dataclass(frozen=True)
class CompanyReplayInputAudit:
    trade_date: date
    profile: ScoringProfileId
    strategy: Strategy
    failure_reasons: tuple[str, ...]
    commit_kind: str | None = None
    observed_at: datetime | None = None
    seats: int | None = None
    input_observed_at: datetime | None = None
    population_count: int | None = None
    population_hash: str | None = None
    features_after_close: int | None = None
    quotes_after_close: int | None = None
    committed_at: datetime | None = None
    freeze_hash: str | None = None
    record_hash: str | None = None
    model_hash: str | None = None
    model_trained_at: datetime | None = None
    model_source_cutoff: date | None = None
    model_adopted_at: datetime | None = None
    model_generated_at: datetime | None = None
    model_quote_as_of: datetime | None = None
    missing_probabilities: int | None = None
    model_evidence_gaps: tuple[str, ...] = ()
    rejected_count: int | None = None
    selection: FrozenSelectionReview | None = None
    replay_digest: str | None = None
    replay_issue: str | None = None
    local_event_hash: str | None = None
    benchmark_sha256: str | None = None
    replay_quotes: ReplayQuoteAudit | None = None
    fallback_check: FallbackVerification | None = None

    @property
    def blocks_reconstruction(self) -> bool:
        """Only a full replay using the original D25 tree can resolve the missing raw rank."""
        return bool(self.model_evidence_gaps or set(self.failure_reasons) - {"research_d25_raw_rank_unavailable"})


@dataclass(frozen=True, slots=True)
class ReplaySeatChange:
    arm: str
    code: str
    before_rank: int | None
    after_rank: int | None
    before_action: str | None
    after_action: str | None
    before_reasons: tuple[str, ...]
    after_reasons: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class BlindReplayDay:
    trade_date: date
    signal_identity: str
    config_identity: str
    model_identity: str
    current_company: str
    current_published_at: datetime
    candidate_company: str
    candidate_published_at: datetime
    benchmark_count: int
    benchmark_sha256: str
    selections: tuple[CompanyReplaySelection, ...]
    changes: tuple[ReplaySeatChange, ...]


@dataclass(frozen=True, slots=True)
class FallbackVerification:
    """Actual post-close decisions only. These never provide a seal for settlement."""

    failure_reason: str | None
    current_company: str | None = None
    candidate_company: str | None = None
    prediction_dates: tuple[date, ...] = ()
    selections: tuple[CompanyReplaySelection, ...] = ()
    changes: tuple[ReplaySeatChange, ...] = ()


@dataclass(frozen=True, slots=True)
class RealReplayEvidence:
    blind_days: tuple[BlindReplayDay, ...]
    failure_reasons: tuple[str, ...]
    days: tuple[CompanyReplayDay, ...] | None = None
    replays_sha256: str | None = None
    outcomes_sha256: str | None = None


class CompanyReplayEvidencePort(Protocol):
    def inspect_input(
        self, trade_date: date, profile: ScoringProfileId, target: PredictionTarget,
        *, include_rows: bool = False,
    ) -> CompanyReplayInputAudit: ...

    def inspect(self) -> CompanyReplayReadiness: ...

    def verify_fallback(
        self, audit: CompanyReplayInputAudit, target: PredictionTarget, adoption_sha256: str,
    ) -> FallbackVerification: ...

    def read_point_in_time(
        self, readiness: CompanyReplayReadiness, audits: tuple[CompanyReplayInputAudit, ...], *, evaluation_at: datetime,
        prepare_outcomes: str | None = None,
    ) -> RealReplayEvidence: ...

    def read_mature_days(
        self, *, readiness: CompanyReplayReadiness, evaluation_at: datetime,
    ) -> tuple[CompanyReplayDay, ...] | None: ...


@dataclass(frozen=True)
class CompanyReplayReport:
    status: Literal[
        "historical_data_insufficient", "fixture_diagnostics_completed", "fixture_diagnostics_partial",
        "point_in_time_blind_completed", "point_in_time_diagnostics_completed", "point_in_time_diagnostics_partial",
        "point_in_time_outcomes_prepared",
    ]
    evidence_kind: CompanyReplayEvidenceKind | None
    profile: ScoringProfileId | None
    strategy: Strategy | None
    target_bps: int | None
    failure_reasons: tuple[str, ...]
    metrics: CompanyReplayMetrics | None = None
    input_audits: tuple[CompanyReplayInputAudit, ...] = ()
    blind_days: tuple[BlindReplayDay, ...] = ()
    replays_sha256: str | None = None
    outcomes_sha256: str | None = None


def _input_gaps(audits: tuple[CompanyReplayInputAudit, ...], reasons: tuple[str, ...] = ()) -> tuple[str, ...]:
    # Matching a saved production trace cannot reconstruct independent company and market inputs.
    gaps = set(reasons)
    for audit in audits:
        gaps.update(audit.failure_reasons)
        gaps.update(audit.model_evidence_gaps)
        if audit.replay_issue:
            gaps.add(audit.replay_issue)
    gaps.add("independent_point_in_time_replay_proof_unavailable")
    return tuple(sorted(gaps))


def ExecuteCompanyReplay(
    evidence: CompanyReplayEvidencePort, targets: PredictionTargets, *, evaluation_at: datetime,
    audit_dates: tuple[date, ...] = (),
    audit_population: tuple[ScoringProfileId, Strategy] | None = None,
    fallback_adoption_sha256: str | None = None,
    prepare_outcomes: str | None = None,
) -> CompanyReplayReport:
    if prepare_outcomes is not None and audit_dates:
        raise ValueError("settlement preparation cannot audit dates")
    if audit_population is not None and len(audit_dates) != 1:
        raise ValueError("population details require one explicit signal date")
    if fallback_adoption_sha256 is not None and len(audit_dates) != 1:
        raise ValueError("fallback verification requires one explicit signal date")
    audits: tuple[CompanyReplayInputAudit, ...] = ()
    if audit_dates:
        audits = tuple(
            evidence.inspect_input(
                day, profile, targets.for_profile(profile, strategy), include_rows=audit_population is not None,
            )
            for day in audit_dates
            for strategy in (Strategy.TOMORROW, Strategy.D25)
            for profile in SCORING_PROFILE_IDS
            if audit_population is None or (profile, strategy) == audit_population
        )
        if fallback_adoption_sha256 is not None:
            audits = tuple(
                replace(
                    audit,
                    fallback_check=(
                        FallbackVerification("fallback_commit_in_future")
                        if audit.committed_at is not None and audit.committed_at > evaluation_at
                        else evidence.verify_fallback(
                            audit, targets.for_profile(audit.profile, audit.strategy), fallback_adoption_sha256,
                        )
                    ),
                )
                for audit in audits
            )
        return CompanyReplayReport(
            "historical_data_insufficient", "point_in_time", None, None, None, _input_gaps(audits), input_audits=audits,
        )
    readiness = evidence.inspect()
    if prepare_outcomes is not None and readiness.evidence_kind == "fixture":
        raise ValueError("settlement preparation requires point-in-time evidence")
    profile, target = readiness.profile, readiness.target
    strategy = target.strategy if target is not None else None
    target_bps = target.threshold_bps if target is not None else None
    if readiness.evidence_kind is not None and (
        profile is None or target is None or targets.for_profile(profile, target.strategy) != target
    ):
        raise ValueError("company replay prediction target differs from the configured profile and strategy")
    real: RealReplayEvidence | None = None
    if readiness.evidence_kind == "point_in_time":
        assert profile is not None and target is not None
        audits = tuple(evidence.inspect_input(day, profile, target) for day in readiness.trade_dates)
        # When only the capture is missing, the reader reports the affected signal dates.
        if readiness.failure_reasons or not audits or any(audit.blocks_reconstruction for audit in audits):
            return CompanyReplayReport(
                "historical_data_insufficient", readiness.evidence_kind, profile, strategy, target_bps,
                _input_gaps(audits, readiness.failure_reasons), input_audits=audits,
            )
        real = evidence.read_point_in_time(readiness, audits, evaluation_at=evaluation_at, prepare_outcomes=prepare_outcomes)
        days = real.days
        if real.failure_reasons or days is None:
            return CompanyReplayReport(
                "historical_data_insufficient" if real.failure_reasons else
                "point_in_time_outcomes_prepared" if real.outcomes_sha256 else "point_in_time_blind_completed",
                readiness.evidence_kind, profile, strategy, target_bps, real.failure_reasons,
                input_audits=audits, blind_days=real.blind_days, replays_sha256=real.replays_sha256,
                outcomes_sha256=real.outcomes_sha256,
            )
    elif readiness.failure_reasons:
        return CompanyReplayReport(
            "historical_data_insufficient",
            readiness.evidence_kind,
            profile,
            strategy,
            target_bps,
            readiness.failure_reasons,
        )
    elif readiness.evidence_kind == "fixture":
        days = evidence.read_mature_days(readiness=readiness, evaluation_at=evaluation_at)
    else:
        raise ValueError("company replay requires admitted evidence")
    if days is None:
        return CompanyReplayReport(
            "historical_data_insufficient",
            readiness.evidence_kind,
            profile,
            strategy,
            target_bps,
            ("mature_replay_evidence_unavailable",),
        )
    metrics = EvaluateCompanyReplay(days)
    incomplete = any(
        item.known_return_days < len(metrics.trade_dates)
        or min(item.known_targets, item.known_risk_outcomes, item.known_entries, item.known_exits) < item.seats
        for item in metrics.seats
    )
    return CompanyReplayReport(
        ("fixture_diagnostics_partial" if incomplete else "fixture_diagnostics_completed") if real is None
        else ("point_in_time_diagnostics_partial" if incomplete else "point_in_time_diagnostics_completed"),
        readiness.evidence_kind,
        profile,
        strategy,
        target_bps,
        ("mature_outcome_fields_incomplete",) if incomplete else (),
        metrics,
        input_audits=audits,
        blind_days=real.blind_days if real else (),
        replays_sha256=real.replays_sha256 if real else None,
    )


__all__ = [
    "BlindReplayDay",
    "RealReplayEvidence",
    "ReplayQuoteAudit",
    "ReplaySeatChange",
    "CompanyReplayEvidenceKind",
    "CompanyReplayEvidencePort",
    "CompanyReplayInputAudit",
    "CompanyReplayReadiness",
    "CompanyReplayReport",
    "ExecuteCompanyReplay",
    "FallbackVerification",
]
