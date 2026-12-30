"""V1 admission, isolated probability fitting and publication resource lifetimes."""

from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import replace
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

import pytest

from tests.helpers.training.current_industry import CurrentIndustrySnapshotFixture
from trader.recommendation.domain.publication.models import Strategy
from trader.training.application.learned_rank_training import (
    LearnedRankFittingPort,
    LearnedRankSamplesPort,
    LearnedRankTrainingOperationError,
    LearnedRankTrainingSessionPort,
    PreparedLearnedRankSamples,
    TrainLearnedRank,
)
from trader.training.domain.d25_assessment import D25ProbabilityAssessment, D25ProbabilityReceipt
from trader.training.domain.probability_calibration import ProbabilityCalibration
from trader.training.domain.v1.learned_rank import LearnedRankDateSplit, V1TrainingSettings
from trader.training.domain.v1.training_plan import (
    BuildLearnedRankReadDates,
    BuildLearnedRankTrainingPlan,
    LearnedRankPartitionCoverage,
    LearnedRankSampleCounts,
    LearnedRankTrainingDateRequirements,
    LearnedRankTrainingPlan,
    LearnedRankTrainingSource,
)
from trader.training.entrypoints.profile_training import ProjectLearnedRankTrainingResult


def _settings() -> V1TrainingSettings:
    return V1TrainingSettings(
        fit_dates=30, calibration_gap_dates=5, calibration_dates=5, validation_dates=5,
        embargo_dates=5, minimum_training_rows=10, l2_penalty=1.0,
    )


class _Training:
    def __init__(
        self, *, missing_coverage: bool = False, error: type[Exception] | None = None, coverage_case: str | None = None,
        cleanup_error: type[Exception] | None = None, scope_error: type[Exception] | None = None,
    ) -> None:
        calendar = tuple(date(2024, 1, 1) + timedelta(days=index) for index in range(340))
        self.source = LearnedRankTrainingSource(
            "a" * 64, "b" * 64, "c" * 64, calendar[-3], calendar, "d" * 64,
            industry_snapshot=CurrentIndustrySnapshotFixture(("600001",)),
        )
        self.settings = _settings()
        self.progress = None
        self.events: list[str] = []
        self.scopes: list[str] = []
        self.receipt: D25ProbabilityReceipt | None = None
        self.fitted: D25ProbabilityReceipt | None = None
        self.missing_coverage = missing_coverage
        self.error = error
        self.required_bytes = 0
        self.coverage_case = coverage_case
        self.cleanup_error = cleanup_error
        self.scope_error = scope_error
        self.published_calls = 0

    @contextmanager
    def open(self) -> Iterator[LearnedRankTrainingSessionPort]:
        self.scopes.append("source")
        try:
            yield self
        finally:
            self.scopes.remove("source")
            if self.scope_error is not None:
                raise self.scope_error("private source scope detail")

    def check_cancelled(self) -> None:
        pass

    def date_upper_bounds(self, plan):
        return tuple(item.observe(item.required_dates, "metadata_upper_bound") for item in LearnedRankTrainingDateRequirements(plan))

    def read_probability(self, split: LearnedRankDateSplit) -> D25ProbabilityReceipt | None:
        if self.receipt is not None:
            assert split.validation == self.receipt.assessment.validation_dates
            self.events.append("validated")
        return self.receipt

    @contextmanager
    def samples(self) -> Iterator[LearnedRankSamplesPort]:
        self.events.append("samples_open")
        self.scopes.append("samples")
        try:
            yield self
        finally:
            self.scopes.remove("samples")
            self.events.append("samples_closed")
            if self.cleanup_error is not None:
                raise self.cleanup_error("private sample cleanup detail")

    def build(self, plan: LearnedRankTrainingPlan) -> PreparedLearnedRankSamples:
        split, = plan.splits
        coverage = [
            LearnedRankPartitionCoverage(Strategy.D25, "fitting", 30, 30, 300),
            LearnedRankPartitionCoverage(Strategy.D25, "calibration", 5, 5, 50),
            LearnedRankPartitionCoverage(Strategy.D25, "validation", len(split.validation), len(split.validation), 50),
        ]
        if self.missing_coverage:
            coverage[-1] = replace(coverage[-1], effective_dates=coverage[-1].effective_dates - 1)
        if self.coverage_case == "empty":
            coverage = []
        elif self.coverage_case == "missing_head":
            coverage = [item for item in coverage if item.strategy is Strategy.TOMORROW]
        elif self.coverage_case == "missing_partition":
            coverage = coverage[1:]
        elif self.coverage_case == "duplicate":
            coverage.append(coverage[0])
        elif self.coverage_case == "duplicate_missing":
            coverage[-1] = coverage[0]
        elif self.coverage_case == "unknown_head":
            coverage[0] = replace(coverage[0], strategy=Strategy.LONG)
        elif self.coverage_case == "unknown_partition":
            coverage[0] = replace(coverage[0], partition="unknown")
        elif self.coverage_case == "forged_fitting_dates":
            coverage[0] = replace(coverage[0], expected_dates=1, effective_dates=1)
        elif self.coverage_case == "forged_validation_dates":
            coverage[-1] = replace(coverage[-1], expected_dates=1, effective_dates=1)
        elif self.coverage_case == "wrong_expected_dates":
            coverage[-1] = replace(coverage[-1], expected_dates=1)
        dates = tuple(
            requirement.observe(requirement.required_dates[:next((
                item.effective_dates for item in coverage
                if item.strategy is requirement.strategy and item.partition == requirement.partition
            ), len(requirement.required_dates))], "sample_index")
            for requirement in LearnedRankTrainingDateRequirements(plan)
        )
        return PreparedLearnedRankSamples(
            LearnedRankSampleCounts(3400, 400, 0, 0, 0, 0), tuple(coverage), 123, date_coverage=dates,
        )

    @contextmanager
    def fitting(self, required_bytes: int) -> Iterator[LearnedRankFittingPort]:
        self.events.append("fitting_open")
        self.scopes.append("fitting")
        self.required_bytes = required_bytes
        try:
            yield self
        finally:
            self.scopes.remove("fitting")
            self.events.append("fitting_closed")

    def fit_probability(self, split: LearnedRankDateSplit) -> None:
        self.events.append("fit:d25")
        if self.error is not None:
            raise self.error("controlled_fit_failure")
        self.fitted = D25ProbabilityReceipt(
            "e" * 64,
            D25ProbabilityAssessment(split.validation, split.validation, 50, 50, 50, 25, 300, 150, 0.2, 0.25, 0.15, 0.18, 0.9),
            ProbabilityCalibration("fitted", 1.0, 0.0, 1.0, 50, 25, 0.5, False),
            datetime(2026, 1, 1, tzinfo=ZoneInfo("Asia/Shanghai")),
        )

    def publish_probability(self) -> D25ProbabilityReceipt:
        assert self.scopes == ["source", "samples"] and self.fitted is not None
        self.events.append("published")
        self.published_calls += 1
        self.receipt = self.fitted
        return self.receipt


def test_complete_probability_is_published_after_fitting_resources_are_released() -> None:
    training = _Training()

    result = TrainLearnedRank(training)

    assert result.status == "engineering_ready" and training.receipt is not None
    assert result.probability == training.receipt
    assert training.events == [
        "samples_open", "fitting_open", "fit:d25",
        "fitting_closed", "published", "samples_closed",
    ]
    assert training.scopes == []
    assert training.required_bytes == 400 * 512 + 256 * 1024**2


def test_v1_metadata_upper_bound_is_not_exact_sample_evidence(monkeypatch):
    training = _Training()
    build = training.build

    def wrong_basis(plan):
        prepared = build(plan)
        return replace(prepared, date_coverage=tuple(
            replace(item, basis="metadata_upper_bound") for item in prepared.date_coverage
        ))

    monkeypatch.setattr(training, "build", wrong_basis)
    result = TrainLearnedRank(training)
    assert result.status == "failed"
    assert result.failure_reasons == ("learned_rank_sample_coverage_contract_invalid",)
    assert training.events == ["samples_open", "samples_closed"]


class _CompletionFailure:
    def publish(self, event):
        if event.stage == "artifact_publish" and event.state == "completed":
            raise BrokenPipeError("private completion detail")


@pytest.mark.parametrize(("failure", "stage"), (
    ("notification", "completion_notification"), ("samples", "sample_cleanup"), ("source", "scope_cleanup"),
))
def test_post_commit_operation_failures_preserve_v1_heads_and_are_public_diagnostics(failure: str, stage: str) -> None:
    training = _Training(
        cleanup_error=OSError if failure == "samples" else None,
        scope_error=OSError if failure == "source" else None,
    )
    if failure == "notification":
        training.progress = _CompletionFailure()

    result = TrainLearnedRank(training)

    assert result.status == "engineering_ready" and training.receipt is not None
    assert result.probability == training.receipt and not result.failure_reasons
    assert training.published_calls == 1 and training.scopes == []
    assert len(result.post_commit_issues) == 1
    assert result.post_commit_issues[0].stage == stage
    payload = ProjectLearnedRankTrainingResult(result)
    assert payload["post_commit_issues"][0]["stage"] == stage
    assert len(payload["heads"]) == 1
    assert "private" not in str(payload)

    training.cleanup_error = training.scope_error = None
    reused = TrainLearnedRank(training)
    assert reused.reused and reused.probability == result.probability
    assert training.published_calls == 1


def test_incomplete_validation_dates_block_fitting_and_publication() -> None:
    training = _Training(missing_coverage=True)

    result = TrainLearnedRank(training)

    assert result.status == "blocked" and result.probability is None
    assert result.failure_reasons == ("learned_rank_sample_dates_insufficient:d25:validation",)
    assert training.events == ["samples_open", "samples_closed"]
    assert training.scopes == [] and training.receipt is None


@pytest.mark.parametrize("case", (
    "empty", "missing_head", "missing_partition", "duplicate", "duplicate_missing", "unknown_head", "unknown_partition",
))
def test_incomplete_or_ambiguous_v1_coverage_never_enters_fitting(case: str) -> None:
    training = _Training(coverage_case=case)

    result = TrainLearnedRank(training)

    assert result.status == "failed" and result.probability is None
    assert result.failure_reasons == ("learned_rank_sample_coverage_contract_invalid",)
    assert training.events == ["samples_open", "samples_closed"]
    assert training.scopes == [] and training.receipt is None


@pytest.mark.parametrize(("case", "reason"), (
    ("forged_fitting_dates", "learned_rank_sample_dates_insufficient:d25:fitting"),
    ("forged_validation_dates", "learned_rank_sample_dates_insufficient:d25:validation"),
    ("wrong_expected_dates", "learned_rank_sample_dates_insufficient:d25:validation"),
))
def test_v1_coverage_counts_are_admitted_against_the_actual_plan(case: str, reason: str) -> None:
    training = _Training(coverage_case=case)

    result = TrainLearnedRank(training)

    assert result.status == "blocked" and result.probability is None
    assert result.failure_reasons == (reason,)
    assert training.events == ["samples_open", "samples_closed"]
    assert training.scopes == [] and training.receipt is None


@pytest.mark.parametrize("error", (LearnedRankTrainingOperationError, InterruptedError))
def test_event_fit_failure_releases_all_resources_without_publishing(error: type[Exception]) -> None:
    training = _Training(error=error)

    if error is InterruptedError:
        with pytest.raises(InterruptedError, match="controlled_fit_failure"):
            TrainLearnedRank(training)
    else:
        result = TrainLearnedRank(training)
        assert result.status == "failed" and result.probability is None
        assert result.failure_reasons == ("controlled_fit_failure",)
        assert result.diagnostic.causes[0].code == "controlled_fit_failure"
    assert training.events[-2:] == ["fitting_closed", "samples_closed"]
    assert training.scopes == [] and training.receipt is None


def test_exact_reuse_validates_model_without_sample_or_fitting_scopes() -> None:
    training = _Training()
    original = TrainLearnedRank(training)
    training.events.clear()

    result = TrainLearnedRank(training)

    assert result.reused and result.probability == original.probability and result.run_id == original.run_id
    assert training.events == ["validated"] and training.scopes == []
    assert result.sample_database_peak_bytes == 0


def test_read_window_keeps_warmup_and_excludes_future_calendar_dates() -> None:
    training = _Training()
    plan = BuildLearnedRankTrainingPlan(training.source, training.settings)

    dates = BuildLearnedRankReadDates(training.source.calendar, training.source.source_cutoff, training.settings)

    earliest = min(day for split in plan.splits for day in split.sample_dates)
    first_position = training.source.calendar.index(earliest) - training.settings.history_sessions
    assert min(dates) == training.source.calendar[first_position]
    assert max(dates) == training.source.source_cutoff
    assert all(day in dates for split in plan.splits for day in split.sample_dates)
