"""Pure production training plans, without model files or native fitting state."""

from dataclasses import dataclass, field
from datetime import date
from typing import Literal, cast

from trader.infra.serialization.canonical_codec import CanonicalDigest
from trader.recommendation.domain.outcomes.prediction_target import PredictionTarget
from trader.recommendation.domain.publication.models import Strategy
from trader.recommendation.domain.scoring.profile_identity import ScoringProfileId
from trader.training.domain.daily_training_input import DailyInputFailures, FrozenDailyInputDescriptor
from trader.training.domain.production_diagnostic_dates import (
    BuildProductionDiagnosticDatePlan,
    ProductionDiagnosticDatePlan,
    V2EvaluationWindow,
)
from trader.training.domain.training_date_coverage import TrainingDatePartition, TrainingDateRequirement
from trader.training.domain.training_input_identity import BuildTrainingInputHash


@dataclass(frozen=True)
class ProfileTrainingHead:
    strategy: Strategy
    maturity_sessions: int
    training_contract_hash: str


@dataclass(frozen=True)
class ProfileTrainingSource:
    profile_id: ScoringProfileId
    algorithm: Literal["lightgbm", "lambdarank", "tra"]
    calendar: tuple[date, ...]
    source_cutoff: date
    snapshot_hash: str
    input_scope: Literal["complete_manifest"]
    training_codes: int
    universe_codes: int
    fit_sessions: int
    history_sessions: int
    minimum_industry_training_rows: int | None
    heads: tuple[ProfileTrainingHead, ...]
    descriptor: FrozenDailyInputDescriptor
    target_matches: bool = True
    target: PredictionTarget = field(kw_only=True)
    industry_content_hash: str = field(kw_only=True)
    v2_window: V2EvaluationWindow | None = field(default=None, kw_only=True)

    def __post_init__(self) -> None:
        if (
            tuple((head.strategy, head.maturity_sessions) for head in self.heads)
            != ((Strategy.D25, 5),)
            or self.target.strategy is not Strategy.D25
            or (self.profile_id, self.algorithm) not in {("v2", "lightgbm"), ("v3", "lambdarank"), ("v5", "tra")}
            or (self.profile_id != "v3" and (
                type(self.minimum_industry_training_rows) is not int or self.minimum_industry_training_rows < 1
            ))
        ):
            raise ValueError("profile_training_source_contract_invalid")

    @property
    def training_input_hash(self) -> str:
        return BuildTrainingInputHash(self.snapshot_hash, self.industry_content_hash)


@dataclass(frozen=True)
class PlannedTrainingHead:
    strategy: Strategy
    label_cutoff: date
    training_contract_hash: str


@dataclass(frozen=True)
class ProfileTrainingPlan:
    source: ProfileTrainingSource
    split: ProductionDiagnosticDatePlan
    heads: tuple[PlannedTrainingHead, ...]
    run_id: str


def BuildProfileDiagnosticPlan(
    calendar: tuple[date, ...],
    *,
    source_cutoff: date,
    fit_sessions: int,
    history_sessions: int,
    algorithm: Literal["lightgbm", "lambdarank", "tra"],
    v2_window: V2EvaluationWindow | None = None,
) -> ProductionDiagnosticDatePlan:
    if (algorithm == "lightgbm") != (v2_window is not None):
        raise ValueError("d25_v2_evaluation_window_invalid")
    return BuildProductionDiagnosticDatePlan(
        calendar,
        source_cutoff=source_cutoff,
        fit_sessions=fit_sessions,
        early_stopping_sessions=20 if algorithm == "lambdarank" else 0,
        history_sessions=history_sessions,
        history_excludes_signal=True,
        v2_window=v2_window,
    )


def BuildProfileTrainingPlan(source: ProfileTrainingSource) -> ProfileTrainingPlan:
    failures = DailyInputFailures(
        source.descriptor, expected_manifest_hash=source.snapshot_hash, expected_source_cutoff=source.source_cutoff,
        expected_sessions=len(source.calendar),
    )
    if failures:
        raise ValueError(failures[0])
    split = BuildProfileDiagnosticPlan(
        source.calendar,
        source_cutoff=source.source_cutoff,
        fit_sessions=source.fit_sessions,
        history_sessions=source.history_sessions,
        algorithm=source.algorithm,
        v2_window=source.v2_window,
    )
    position = source.calendar.index(source.source_cutoff)
    if any(position < head.maturity_sessions for head in source.heads):
        raise ValueError("history_training_data_incomplete")
    heads = tuple(
        PlannedTrainingHead(
            head.strategy,
            source.calendar[position - head.maturity_sessions],
            head.training_contract_hash,
        )
        for head in source.heads
    )
    head, = heads
    run_id = ProfileTrainingRunId(
        source.profile_id,
        source.training_input_hash,
        source.target,
        split,
        head.training_contract_hash,
    )
    return ProfileTrainingPlan(source, split, heads, run_id)


def ProfileTrainingRunId(
    profile: ScoringProfileId,
    input_hash: str,
    target: PredictionTarget,
    split: ProductionDiagnosticDatePlan,
    contract_hash: str,
) -> str:
    """Bind the single D25 event model to its planned dates for training and readback."""
    return CanonicalDigest((profile, input_hash, target.identity, split.content_hash, ((target.strategy.value, contract_hash),)))


def ProfileTrainingDateRequirements(plan: ProfileTrainingPlan) -> tuple[TrainingDateRequirement, ...]:
    return tuple(
        TrainingDateRequirement(head.strategy, cast(TrainingDatePartition, partition), plan.source.source_cutoff, head.label_cutoff, dates)
        for head in plan.heads
        for partition, dates in (
            ("fitting", plan.split.fitting_dates), ("early_stopping", plan.split.early_stopping_dates),
            ("calibration", plan.split.calibration_dates), ("validation", plan.split.validation_dates),
        )
        if dates
    )


__all__ = [
    "BuildProfileDiagnosticPlan",
    "BuildProfileTrainingPlan",
    "PlannedTrainingHead",
    "ProfileTrainingHead",
    "ProfileTrainingPlan",
    "ProfileTrainingSource",
    "ProfileTrainingRunId",
    "ProfileTrainingDateRequirements",
]
