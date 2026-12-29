"""V1 Logistic training decisions over explicit sample, fitting and publication ports."""

from contextlib import AbstractContextManager
from dataclasses import dataclass, field
from datetime import date
from typing import Literal, Protocol

from trader.recommendation.domain.publication.models import Strategy
from trader.training.application.error_diagnostics import CaptureTrainingError, TrainingErrorDiagnostic
from trader.training.application.training_diagnostics import (
    BuildTrainingOperationIssue,
    NotifyTrainingCommit,
    TrainingIssueStage,
    TrainingOperationIssue,
)
from trader.training.application.training_progress import (
    TrainingFitCounts,
    TrainingProgress,
    TrainingProgressPort,
    TrainingProgressState,
    TrainingStage,
)
from trader.training.domain.d25_assessment import D25ProbabilityReceipt
from trader.training.domain.training_date_coverage import (
    TrainingDateBasis,
    TrainingDateCoverage,
    TrainingDateCoverageMatches,
)
from trader.training.domain.v1.learned_rank import (
    LearnedRankDateSplit,
    V1TrainingSettings,
)
from trader.training.domain.v1.training_plan import (
    BuildLearnedRankTrainingPlan,
    EstimateLearnedRankFittingBytes,
    LearnedRankCoverageFailures,
    LearnedRankPartitionCoverage,
    LearnedRankSampleCounts,
    LearnedRankTrainingDateRequirements,
    LearnedRankTrainingPlan,
    LearnedRankTrainingSource,
)


@dataclass(frozen=True)
class V1TrainingResult:
    status: Literal["engineering_ready", "blocked", "failed"]
    run_id: str
    training_input_hash: str
    sample_database_peak_bytes: int
    splits: tuple[LearnedRankDateSplit, ...] = ()
    sample_counts: LearnedRankSampleCounts | None = None
    failure_reasons: tuple[str, ...] = ()
    coverage: tuple[LearnedRankPartitionCoverage, ...] = ()
    reused: bool = False
    post_commit_issues: tuple[TrainingOperationIssue, ...] = ()
    date_coverage: tuple[TrainingDateCoverage, ...] = ()
    diagnostic: TrainingErrorDiagnostic | None = None
    probability: D25ProbabilityReceipt | None = None
    source_cutoff: date | None = None


@dataclass(frozen=True)
class PreparedLearnedRankSamples:
    counts: LearnedRankSampleCounts
    coverage: tuple[LearnedRankPartitionCoverage, ...]
    peak_bytes: int
    date_coverage: tuple[TrainingDateCoverage, ...] = field(kw_only=True)


class LearnedRankTrainingOperationError(RuntimeError):
    """A resource boundary failed with the original stable failure classification."""


class LearnedRankFittingPort(Protocol):
    def fit_probability(self, split: LearnedRankDateSplit) -> None: ...


class LearnedRankSamplesPort(Protocol):
    def build(self, plan: LearnedRankTrainingPlan) -> PreparedLearnedRankSamples: ...

    def fitting(self, required_bytes: int) -> AbstractContextManager[LearnedRankFittingPort]: ...


class LearnedRankInspectionPort(Protocol):
    @property
    def source(self) -> LearnedRankTrainingSource: ...

    @property
    def settings(self) -> V1TrainingSettings: ...

    def check_cancelled(self) -> None: ...

    def read_probability(self, split: LearnedRankDateSplit) -> D25ProbabilityReceipt | None: ...


class LearnedRankTrainingSessionPort(LearnedRankInspectionPort, Protocol):
    @property
    def progress(self) -> TrainingProgressPort | None: ...

    def samples(self) -> AbstractContextManager[LearnedRankSamplesPort]: ...

    def date_upper_bounds(self, plan: LearnedRankTrainingPlan) -> tuple[TrainingDateCoverage, ...]: ...

    def publish_probability(self) -> D25ProbabilityReceipt: ...


class LearnedRankTrainingPort(Protocol):
    def open(self) -> AbstractContextManager[LearnedRankTrainingSessionPort]: ...


def InspectLearnedRankTraining(session: LearnedRankInspectionPort) -> V1TrainingResult | None:
    session.check_cancelled()
    try:
        plan = BuildLearnedRankTrainingPlan(session.source, session.settings)
    except ValueError:
        return None
    probability = session.read_probability(plan.splits[0])
    if probability is None:
        return None
    session.check_cancelled()
    return V1TrainingResult(
        "engineering_ready", session.source.identity_hash, session.source.training_input_hash, 0, plan.splits, reused=True, source_cutoff=session.source.source_cutoff,
        probability=probability,
    )


def TrainLearnedRank(operations: LearnedRankTrainingPort) -> V1TrainingResult:
    run_id = input_hash = ""
    counts: LearnedRankSampleCounts | None = None
    peak_bytes = 0
    coverage: tuple[LearnedRankPartitionCoverage, ...] = ()
    date_coverage: tuple[TrainingDateCoverage, ...] = ()
    published_splits: tuple[LearnedRankDateSplit, ...] | None = None
    probability = None
    post_commit_issues: list[TrainingOperationIssue] = []
    post_commit_stage: TrainingIssueStage = "scope_cleanup"
    try:
        with operations.open() as session:
            source = session.source
            run_id, input_hash = source.identity_hash, source.training_input_hash
            reused = InspectLearnedRankTraining(session)
            if reused is not None:
                return reused
            try:
                plan = BuildLearnedRankTrainingPlan(source, session.settings)
            except ValueError as exc:
                if str(exc) != "learned_rank_calendar_insufficient":
                    raise
                return V1TrainingResult("blocked", run_id, input_hash, peak_bytes, failure_reasons=(str(exc),))
            date_coverage = session.date_upper_bounds(plan)
            admission = InspectLearnedRankDateAdmission(plan, date_coverage, basis="metadata_upper_bound")
            if admission is not None:
                return admission
            with session.samples() as samples:
                prepared = samples.build(plan)
                counts, coverage, peak_bytes = prepared.counts, prepared.coverage, prepared.peak_bytes
                date_coverage = (*date_coverage, *prepared.date_coverage)
                failures = LearnedRankCoverageFailures(coverage, plan)
                if failures:
                    status: Literal["failed", "blocked"] = "failed" if failures == ("learned_rank_sample_coverage_contract_invalid",) else "blocked"
                    return V1TrainingResult(
                        status, run_id, input_hash, peak_bytes, (), counts, failures, coverage,
                        date_coverage=date_coverage,
                    )
                admission = InspectLearnedRankDateAdmission(plan, prepared.date_coverage, basis="sample_index")
                if admission is not None:
                    return V1TrainingResult(
                        admission.status, run_id, input_hash, peak_bytes, (), counts, admission.failure_reasons,
                        coverage, date_coverage=date_coverage,
                    )
                with samples.fitting(EstimateLearnedRankFittingBytes(coverage)) as fitting:
                    session.check_cancelled()
                    _progress(session.progress, "event_model_fit", "started", Strategy.D25)
                    fitting.fit_probability(plan.splits[0])
                    _progress(session.progress, "event_model_fit", "completed", Strategy.D25)
                _progress(session.progress, "artifact_publish", "started", Strategy.D25)
                session.check_cancelled()
                probability = session.publish_probability()
                published_splits = plan.splits
                issue = NotifyTrainingCommit(session.progress)
                if issue is not None:
                    post_commit_issues.append(issue)
                post_commit_stage = "sample_cleanup"
            post_commit_stage = "scope_cleanup"
        if published_splits is None:
            raise LearnedRankTrainingOperationError("learned_rank_publication_incomplete")
        return V1TrainingResult(
            "engineering_ready", run_id, input_hash, peak_bytes, published_splits, counts, coverage=coverage,
            post_commit_issues=tuple(post_commit_issues),
            date_coverage=date_coverage, probability=probability, source_cutoff=source.source_cutoff,
        )
    except (OSError, RuntimeError, TypeError, ValueError) as exc:
        if published_splits is not None:
            return V1TrainingResult(
                "engineering_ready", run_id, input_hash, peak_bytes, published_splits, counts, coverage=coverage,
                post_commit_issues=(
                    *post_commit_issues, BuildTrainingOperationIssue(post_commit_stage, exc),
                ),
                date_coverage=date_coverage, probability=probability, source_cutoff=source.source_cutoff,
            )
        if not isinstance(exc, LearnedRankTrainingOperationError):
            raise
        return V1TrainingResult(
            "failed", run_id, input_hash, peak_bytes, (), counts, (str(exc),), coverage, date_coverage=date_coverage,
            diagnostic=CaptureTrainingError(exc),
        )


def InspectLearnedRankDateAdmission(
    plan: LearnedRankTrainingPlan, coverage: tuple[TrainingDateCoverage, ...], *, basis: TrainingDateBasis,
) -> V1TrainingResult | None:
    requirements = LearnedRankTrainingDateRequirements(plan)
    if not TrainingDateCoverageMatches(requirements, coverage, basis=basis):
        return V1TrainingResult(
            "failed", plan.source.identity_hash, plan.source.training_input_hash, 0,
            failure_reasons=("learned_rank_sample_coverage_contract_invalid",), date_coverage=coverage,
        )
    failures = tuple(
        f"training_signal_dates_upper_bound_insufficient:{item.strategy.value}:{item.partition}"
        if item.basis == "metadata_upper_bound" else f"learned_rank_sample_dates_insufficient:{item.strategy.value}:{item.partition}"
        for item in coverage if item.missing_dates
    )
    return None if not failures else V1TrainingResult(
        "blocked", plan.source.identity_hash, plan.source.training_input_hash, 0,
        failure_reasons=failures, date_coverage=coverage,
    )


def _progress(
    progress: TrainingProgressPort | None,
    stage: TrainingStage,
    state: TrainingProgressState,
    strategy: Strategy | None,
) -> None:
    if progress is not None:
        completed = int(state == "completed")
        progress.publish(TrainingProgress(
            stage, state, completed, 1, produced_units=completed if stage == "event_model_fit" else 0,
            strategy=strategy,
            fit_counts=TrainingFitCounts(completed, 1, completed, 0) if stage == "event_model_fit" else None,
        ))


__all__ = [
    "V1TrainingResult", "PreparedLearnedRankSamples", "LearnedRankTrainingOperationError",
    "LearnedRankFittingPort", "LearnedRankSamplesPort", "LearnedRankInspectionPort",
    "LearnedRankTrainingSessionPort", "LearnedRankTrainingPort",
    "InspectLearnedRankTraining", "TrainLearnedRank",
    "InspectLearnedRankDateAdmission",
]
