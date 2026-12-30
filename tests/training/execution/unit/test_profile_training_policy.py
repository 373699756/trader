"""Production policy is testable with typed in-memory ports and no SQL or native fitter."""

from contextlib import contextmanager
from dataclasses import replace
from datetime import date, timedelta

import pytest

from tests.helpers.training.current_industry import CurrentIndustrySnapshotFixture
from trader.download.infra.price_columns import PublishedTrainingFields
from trader.recommendation.domain.outcomes.prediction_target import PredictionTarget
from trader.recommendation.domain.publication.models import Strategy
from trader.training.application.profile_training import (
    HeadTrainingResult,
    InspectProfileReuse,
    PreparedTrainingHead,
    PreparedTrainingSamples,
    ProfileTrainingOperationError,
    PublishedTrainingHead,
    TrainProfile,
)
from trader.training.domain.d25_assessment import D25ProbabilityAssessment, D25ProbabilityReceipt
from trader.training.domain.daily_training_input import FrozenDailyInputDescriptor
from trader.training.domain.probability_calibration import ProbabilityCalibration
from trader.training.domain.profile_training import (
    BuildProfileTrainingPlan,
    ProfileTrainingDateRequirements,
    ProfileTrainingHead,
    ProfileTrainingSource,
)
from trader.training.domain.sample_coverage import SampleCoverage
from trader.training.entrypoints.profile_training import ProjectProfileTrainingResult


def _source(sessions=800):
    calendar = tuple(date(2018, 1, 1) + timedelta(days=index) for index in range(sessions))
    descriptor = FrozenDailyInputDescriptor(
        "a" * 64, "baostock_daily_core", calendar[-1], len(calendar), ("code", "trade_date"),
        PublishedTrainingFields(), "same_row", "sha256", True,
    )
    return ProfileTrainingSource(
        "v3", "lambdarank", calendar, calendar[-1], "a" * 64, "complete_manifest", 2, 2, 61, 61, 10,
        (ProfileTrainingHead(Strategy.D25, 5, "c" * 64),),
        descriptor, target=PredictionTarget(Strategy.D25, 100),
        industry_content_hash=CurrentIndustrySnapshotFixture(("600001", "600002")).content_hash,
    )


class _Training:
    def __init__(
        self, *, missing_coverage=False, rejected_head=False, error=None, cleanup_error=False, coverage_case=None,
        scope_error=None,
    ):
        self.source = _source()
        self.calls = []
        self.plan = None
        self.missing_coverage = missing_coverage
        self.rejected_head = rejected_head
        self.error = error
        self.cleanup_error = cleanup_error
        self.coverage_case = coverage_case
        self.scope_error = scope_error

    def read_source(self):
        return self.source

    def date_upper_bounds(self, plan):
        return tuple(item.observe(item.required_dates, "metadata_upper_bound") for item in ProfileTrainingDateRequirements(plan))

    def has_industry_window(self, readable_dates, anchors=None):
        assert readable_dates and (anchors is None or anchors <= readable_dates)
        return True

    def industry_sample_upper_bounds(self, readable_dates, anchors):
        assert anchors <= readable_dates
        return (("银行", 10),)

    def prepare_samples(self, plan, window):
        self.plan = plan
        assert set(plan.split.fitting_dates) <= window.readable_dates
        partitions = (
            ("training", plan.split.fitting_dates), ("early_stopping", plan.split.early_stopping_dates),
            ("calibration", plan.split.calibration_dates), ("validation", plan.split.validation_dates), ("holdout", ()),
        )
        coverage = tuple(
            SampleCoverage("target_d25_class", name, 999, len(days), len(days) * 2, len(days) * 2, ())
            for name, days in partitions
        )
        if self.missing_coverage:
            coverage = (replace(coverage[0], effective_dates=0), *coverage[1:])
        if self.coverage_case == "empty":
            coverage = ()
        elif self.coverage_case == "missing_head":
            coverage = tuple(replace(item, target="target_other") for item in coverage)
        elif self.coverage_case == "missing_partition":
            coverage = coverage[1:]
        elif self.coverage_case == "duplicate":
            coverage = (*coverage, coverage[0])
        elif self.coverage_case == "duplicate_missing":
            coverage = (*coverage[:-1], coverage[0])
        elif self.coverage_case == "unknown_head":
            coverage = (replace(coverage[0], target="target_other"), *coverage[1:])
        elif self.coverage_case == "unknown_partition":
            coverage = (replace(coverage[0], partition="unknown"), *coverage[1:])
        elif self.coverage_case == "forged_dates":
            coverage = (replace(coverage[0], expected_dates=1, effective_dates=1), *coverage[1:])
        self.calls.append("samples")
        dates = tuple(
            requirement.observe(
                requirement.required_dates[:next((
                    item.effective_dates for item in coverage
                    if item.target == "target_d25_class"
                    and item.partition == ("training" if requirement.partition == "fitting" else requirement.partition)
                ), len(requirement.required_dates))],
                "sample_index",
            ) for requirement in ProfileTrainingDateRequirements(plan)
        )
        return PreparedTrainingSamples(coverage, 123, date_coverage=dates)

    @contextmanager
    def fitting(self, plan):
        assert plan is self.plan
        self.calls.append("fitting_open")
        try:
            yield self
        finally:
            self.calls.append("fitting_closed")
            if self.scope_error is not None:
                raise self.scope_error("private scope detail")

    def prepare_head(self, head):
        if self.error is not None:
            raise self.error("controlled fitting failure")
        self.calls.append(head.strategy.value)
        rejected = self.rejected_head and head.strategy is Strategy.D25
        result = HeadTrainingResult(
            head.strategy, "rejected" if rejected else "engineering_ready", "complete_manifest",
            self.plan.run_id, self.source.training_input_hash, 2, 2, "d" * 64, "e" * 64, 1, 122, 40,
            ("structure_invalid",) if rejected else (), label_cutoff=head.label_cutoff, source_cutoff=self.source.source_cutoff,
        )
        return PreparedTrainingHead(result, not rejected)

    def publish_probability(self):
        self.calls.append("published")
        return D25ProbabilityReceipt(
            "e" * 64, D25ProbabilityAssessment(self.plan.split.validation_dates, (), 0, 0, 0, 0, 2, 1, None, None),
            ProbabilityCalibration("fitted", 0.8, 0.0, 0.8, 2, 1, 0.5, False),
            CurrentIndustrySnapshotFixture(("600001", "600002")).observed_at,
        )

    def clear_samples(self):
        self.calls.append("cleared")
        if self.cleanup_error:
            raise ProfileTrainingOperationError("cleanup_failed")

    def sample_peak_bytes(self):
        return 123


@pytest.mark.parametrize("sessions", (800, 2000))
def test_production_plan_uses_the_full_published_calendar_and_mature_labels(sessions):
    source = replace(_source(sessions), fit_sessions=250)
    plan = BuildProfileTrainingPlan(source)
    assert len(plan.source.calendar) == sessions
    assert len(plan.split.fitting_dates) == 250
    assert plan.split.validation_dates[-1] == plan.heads[0].label_cutoff == source.calendar[-6]


@pytest.mark.parametrize("sessions", (799, 801, 800.0))
def test_daily_descriptor_must_match_the_actual_calendar_before_sample_reads(sessions):
    training = _Training()
    training.source = replace(training.source, descriptor=replace(training.source.descriptor, requested_sessions=sessions))
    blocked = TrainProfile(training)
    assert blocked.heads[0].failure_reasons == ("requested_sessions_invalid",)
    assert not training.calls


def test_matching_short_calendar_cannot_shorten_the_production_fit_window():
    with pytest.raises(ValueError, match="production_diagnostic_calendar_insufficient"):
        BuildProfileTrainingPlan(replace(_source(250), fit_sessions=250))


def test_changed_daily_unit_blocks_both_d25_reuse_and_new_sample_generation():
    training = _Training()
    head, = TrainProfile(training).heads
    previous = (PublishedTrainingHead(head, training.source.heads[0].training_contract_hash),)
    assert InspectProfileReuse(training.source, previous) is not None
    descriptor = training.source.descriptor
    fields = tuple(replace(item, unit="lots") if item.name == "raw_volume" else item for item in descriptor.fields)
    training.source = replace(training.source, descriptor=replace(descriptor, fields=fields))
    training.calls.clear()

    assert InspectProfileReuse(training.source, previous) is None
    blocked = TrainProfile(training)
    assert blocked.status == "blocked"
    assert blocked.heads[0].failure_reasons == ("field_raw_volume_unit_invalid",)
    assert not training.calls


def test_application_owns_date_plans_and_event_model_publication_order():
    training = _Training()

    result = TrainProfile(training)

    assert result.status == "engineering_ready"
    assert training.calls == [
        "samples", "fitting_open", "d25", "published", "fitting_closed", "cleared",
    ]
    head, = result.heads
    assert head.label_cutoff == training.source.calendar[-6]
    assert head.model_hash == head.probability.probability_hash
    assert len(training.plan.split.fitting_dates) == 61
    assert len(training.plan.split.early_stopping_dates) == 20


@pytest.mark.parametrize("case", (
    "empty", "missing_head", "missing_partition", "duplicate", "duplicate_missing", "unknown_head", "unknown_partition",
))
def test_incomplete_or_ambiguous_sample_coverage_never_enters_fitting(case):
    training = _Training(coverage_case=case)

    result = TrainProfile(training)

    assert training.calls == ["samples"]
    assert result.status == "blocked"
    assert all(head.failure_reasons == ("profile_training_coverage_contract_invalid",) for head in result.heads)
    assert all(head.model_hash == "" for head in result.heads)


def test_adapter_reported_expected_count_cannot_justify_too_few_effective_dates():
    training = _Training(coverage_case="forged_dates")

    result = TrainProfile(training)

    assert training.calls == ["samples"]
    assert result.status == "blocked"
    assert result.heads[0].failure_reasons == ("profile_training_effective_dates_insufficient",)
    assert result.heads[0].coverage[0].expected_dates == 61


def test_sample_date_gap_blocks_event_model_before_any_native_fit_or_publication():
    training = _Training(missing_coverage=True)

    result = TrainProfile(training)

    assert training.calls == ["samples"]
    assert result.status == "blocked"
    assert result.heads[0].failure_reasons == ("profile_training_effective_dates_insufficient",)
    first, = (tuple(item for item in head.date_coverage if item.basis == "sample_index") for head in result.heads)
    assert first[0].missing_dates


def test_metadata_upper_bound_cannot_replace_exact_sample_index_evidence(monkeypatch):
    training = _Training()
    build = training.prepare_samples

    def wrong_basis(plan, window):
        prepared = build(plan, window)
        return replace(prepared, date_coverage=tuple(
            replace(item, basis="metadata_upper_bound") for item in prepared.date_coverage
        ))

    monkeypatch.setattr(training, "prepare_samples", wrong_basis)
    result = TrainProfile(training)
    assert training.calls == ["samples"]
    assert result.status == "blocked"
    assert all(head.failure_reasons == ("profile_training_coverage_contract_invalid",) for head in result.heads)
    assert result.heads[0].coverage[0].expected_dates == 61


def test_rejected_head_cannot_publish():
    training = _Training(rejected_head=True)

    result = TrainProfile(training)

    assert "published" not in training.calls
    assert result.heads[0].status == "rejected"


@pytest.mark.parametrize("error", (ProfileTrainingOperationError, InterruptedError))
def test_fitting_failure_closes_the_injected_scope_and_cancellation_still_propagates(error):
    training = _Training(error=error)

    if error is InterruptedError:
        with pytest.raises(InterruptedError, match="controlled fitting failure"):
            TrainProfile(training)
    else:
        result = TrainProfile(training)
        assert result.status == "blocked"
        assert all(head.model_hash == "" for head in result.heads)
        assert all(head.diagnostic.causes[0].error_type == "ProfileTrainingOperationError" for head in result.heads)
    assert training.calls[-1] == "fitting_closed"
    assert "published" not in training.calls and "cleared" not in training.calls


def test_post_publication_cleanup_failure_does_not_relabel_an_already_committed_model():
    training = _Training(cleanup_error=True)

    result = TrainProfile(training)

    assert result.status == "engineering_ready"
    assert all(head.model_hash == "e" * 64 for head in result.heads)
    assert training.calls[-2:] == ["fitting_closed", "cleared"]
    assert result.post_commit_issues[0].stage == "sample_cleanup"
    assert result.post_commit_issues[0].error_type == "ProfileTrainingOperationError"


class _CompletionFailure:
    def publish(self, event):
        if event.stage == "artifact_publish" and event.state == "completed":
            raise BrokenPipeError("private completion detail")


@pytest.mark.parametrize("cleanup_error", [False, True])
def test_completed_progress_failure_retains_the_committed_model_and_visible_diagnostics(cleanup_error):
    training = _Training(cleanup_error=cleanup_error)

    result = TrainProfile(training, progress=_CompletionFailure())

    assert result.status == "engineering_ready"
    assert all(head.model_hash == "e" * 64 and not head.failure_reasons for head in result.heads)
    assert training.calls.count("published") == 1
    assert training.calls[-2:] == ["fitting_closed", "cleared"]
    assert tuple(issue.stage for issue in result.post_commit_issues) == (
        ("completion_notification", "sample_cleanup") if cleanup_error else ("completion_notification",)
    )
    payload = ProjectProfileTrainingResult("v3", result)
    issue = payload["post_commit_issues"][0]
    assert issue.pop("diagnostic")["causes"][0]["error_type"] == "BrokenPipeError"
    assert issue == {
        "stage": "completion_notification", "error_type": "BrokenPipeError", "cause_type": None,
    }
    assert "private" not in str(payload)


def test_fitting_scope_exit_failure_after_commit_does_not_erase_the_published_heads():
    training = _Training(scope_error=OSError)

    result = TrainProfile(training)

    assert result.status == "engineering_ready"
    assert all(head.model_hash == "e" * 64 and not head.failure_reasons for head in result.heads)
    assert training.calls.count("published") == 1
    assert training.calls[-1] == "fitting_closed"
    assert result.post_commit_issues[0].stage == "scope_cleanup"
    assert result.post_commit_issues[0].error_type == "OSError"


@pytest.mark.parametrize("mismatch", (None, "source", "industry", "target", "threshold", "label", "contract", "run", "source_cutoff", "diagnostic", "missing_head"))
def test_application_reuses_only_an_event_model_matching_the_current_training_plan(mismatch):
    training = _Training()
    result = TrainProfile(training)
    heads = tuple(PublishedTrainingHead(head, identity.training_contract_hash) for head, identity in zip(
        result.heads, training.source.heads, strict=True,
    ))
    first = heads[0]
    if mismatch == "source":
        first = replace(first, result=replace(first.result, training_input_hash="f" * 64))
    elif mismatch == "industry":
        previous_price_hash = training.source.snapshot_hash
        training.source = replace(training.source, industry_content_hash="f" * 64)
        assert training.source.snapshot_hash == previous_price_hash
    elif mismatch == "target":
        training.source = replace(training.source, target_matches=False)
    elif mismatch == "threshold":
        training.source = replace(training.source, target=PredictionTarget(Strategy.D25, 150))
    elif mismatch == "label":
        first = replace(first, result=replace(first.result, label_cutoff=training.source.source_cutoff))
    elif mismatch == "contract":
        first = replace(first, training_contract_hash="f" * 64)
    elif mismatch == "run":
        first = replace(first, result=replace(first.result, run_id="f" * 64))
    elif mismatch == "source_cutoff":
        first = replace(first, result=replace(first.result, source_cutoff=None))
    elif mismatch == "diagnostic":
        first = replace(first, result=replace(first.result, diagnostic_plan=None))
    heads = () if mismatch == "missing_head" else (first,)

    reused = InspectProfileReuse(training.source, heads)

    if mismatch is None:
        assert reused is not None and reused.reused and reused.heads == result.heads
    else:
        assert reused is None
