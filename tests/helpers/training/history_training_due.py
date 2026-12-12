"""Explicit maintenance inputs for isolated publication and command fixtures."""

from datetime import date, datetime

from tests.helpers.training.current_industry import CurrentIndustrySnapshotFixture
from trader.download.domain.current_industry import CurrentIndustrySnapshot
from trader.recommendation.domain.outcomes.prediction_target import PredictionTarget
from trader.recommendation.domain.publication.models import Strategy
from trader.training.domain.model_publication import ModelPublicationIdentity
from trader.training.domain.training_input_identity import BuildTrainingInputHash
from trader.training.infra.d25.probability_model import D25ProbabilityBinding
from trader.training.infra.history.profile_inspection import D25Publication
from trader.training.infra.history.history_training_expectation import HistoryTrainingExpectation
from trader.training.infra.model_bundles.contracts import TrainedProfileContract


def HistoryTrainingExpectationFixture(
    _profile: TrainedProfileContract, observed_at: datetime,
) -> HistoryTrainingExpectation:
    return HistoryTrainingExpectation(
        CurrentIndustrySnapshotFixture(("600001",), observed_at=observed_at),
        ((Strategy.D25, "9" * 64),),
    )


def D25PublicationFixture(
    snapshot_hash: str, industry: CurrentIndustrySnapshot, source_cutoff: date, label_cutoff: date,
    contract_hash: str = "9" * 64,
) -> D25Publication:
    binding = D25ProbabilityBinding(
        PredictionTarget(Strategy.D25, 100), BuildTrainingInputHash(snapshot_hash, industry.content_hash),
        contract_hash, source_cutoff, label_cutoff, snapshot_hash, industry.content_hash, "d" * 64, industry,
    )
    identity = ModelPublicationIdentity(
        "v3", Strategy.D25, "a" * 64, "b" * 64, label_cutoff, binding.input_hash, binding.training_run_hash, "a" * 64,
    )
    return D25Publication(binding, identity)
