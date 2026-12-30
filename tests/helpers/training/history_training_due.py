"""Explicit maintenance inputs for isolated publication and command fixtures."""

from dataclasses import replace
from datetime import date, datetime, timedelta

from tests.helpers.training.current_industry import CurrentIndustrySnapshotFixture
from trader.download.domain.current_industry import CurrentIndustrySnapshot
from trader.recommendation.domain.outcomes.prediction_target import PredictionTarget
from trader.recommendation.domain.publication.models import Strategy
from trader.recommendation.domain.scoring.profile_identity import ScoringProfileId
from trader.training.domain.model_publication import ModelPublicationIdentity
from trader.training.domain.production_diagnostic_dates import ProductionDiagnosticDatePlan
from trader.training.domain.profile_training import BuildProfileDiagnosticPlan, ProfileTrainingRunId
from trader.training.domain.training_input_identity import BuildTrainingInputHash
from trader.training.infra.d25.contracts import StandardD25Profile
from trader.training.infra.d25.probability_model import D25ProbabilityBinding
from trader.training.infra.history.history_training_expectation import HistoryTrainingExpectation
from trader.training.infra.history.profile_inspection import D25Publication
from trader.training.infra.model_bundles.contracts import TrainedProfileContract


def HistoryTrainingExpectationFixture(
    profile: TrainedProfileContract, observed_at: datetime,
) -> HistoryTrainingExpectation:
    return HistoryTrainingExpectation(
        CurrentIndustrySnapshotFixture(("600001",), observed_at=observed_at),
        ((Strategy.D25, "9" * 64),),
        profile=profile,
    )


def BindDiagnosticRun(profile: ScoringProfileId, binding: D25ProbabilityBinding) -> D25ProbabilityBinding:
    """Give a synthetic standard D25 publication the identity of its actual split."""
    binding, _ = DiagnosticRunFixture(StandardD25Profile(profile), binding)
    return binding


def DiagnosticRunFixture(
    lane: TrainedProfileContract, binding: D25ProbabilityBinding,
) -> tuple[D25ProbabilityBinding, ProductionDiagnosticDatePlan]:
    assert type(binding.date_settings) is int
    split = BuildProfileDiagnosticPlan(
        binding.training_calendar,
        source_cutoff=binding.source_cutoff,
        fit_sessions=binding.date_settings,
        history_sessions=lane.history_sessions,
        algorithm=lane.algorithm,
        v2_window=binding.v2_window,
    )
    run_id = ProfileTrainingRunId(
        lane.profile_id,
        binding.input_hash,
        binding.target,
        split,
        binding.training_contract_hash,
    )
    return replace(binding, training_run_hash=run_id), split


def D25PublicationFixture(
    snapshot_hash: str, industry: CurrentIndustrySnapshot, source_cutoff: date, label_cutoff: date,
    contract_hash: str = "9" * 64,
) -> D25Publication:
    days = tuple(label_cutoff + timedelta(days=offset) for offset in range(-136, 5))
    binding = D25ProbabilityBinding(
        PredictionTarget(Strategy.D25, 100), BuildTrainingInputHash(snapshot_hash, industry.content_hash),
        contract_hash, source_cutoff, label_cutoff, snapshot_hash, industry.content_hash, "d" * 64, industry,
        training_calendar=(*days, source_cutoff), date_settings=1,
    )
    identity = ModelPublicationIdentity(
        "v3", Strategy.D25, "a" * 64, "b" * 64, label_cutoff, binding.input_hash, binding.training_run_hash, "a" * 64,
    )
    binding = BindDiagnosticRun("v3", binding)
    return D25Publication(binding, replace(identity, training_run_hash=binding.training_run_hash))
