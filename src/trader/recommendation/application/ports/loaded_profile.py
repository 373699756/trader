"""Typed application boundary for strategy-aware model scoring."""

from __future__ import annotations

import math
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import date
from types import MappingProxyType
from typing import Literal, Protocol

from trader.recommendation.domain.market.models import FeatureSnapshot
from trader.recommendation.domain.market.return_probabilities import ValidReturnProbabilities
from trader.recommendation.domain.market.v5.features import ModelPriceVolumeSequence
from trader.recommendation.domain.outcomes.prediction_target import PredictionTarget
from trader.recommendation.domain.outcomes.tomorrow_target import TOMORROW_CLOSE_GAIN_TARGET
from trader.recommendation.domain.publication.models import Strategy
from trader.recommendation.domain.scoring.profile_identity import (
    WEIGHTED_EVIDENCE_SCORE_SCALE,
    ScoringProfileId,
)
from trader.recommendation.domain.scoring.residualization import ExposureContract
from trader.training.domain.model_publication import HeadTrainingStatus, ModelPublicationIdentity


@dataclass(frozen=True, slots=True)
class ModelInput:
    """Validated feature vector passed from an application scorer to a head."""

    code: str
    alpha_features: tuple[float, ...]
    industry: str = ""
    sequence: ModelPriceVolumeSequence | None = None

    def __post_init__(self) -> None:
        if len(self.code) != 6 or not self.code.isdigit():
            raise ValueError("model input code is invalid")
        if not self.alpha_features or any(not math.isfinite(value) for value in self.alpha_features):
            raise ValueError("model input alpha features must be non-empty and finite")
        if not isinstance(self.industry, str):
            raise ValueError("model input industry must be text")
        if self.sequence is not None and self.sequence.code != self.code:
            raise ValueError("model sequence belongs to another code")


@dataclass(frozen=True, slots=True)
class ModelPrediction:
    code: str
    target_probability: float | None
    rank_raw: float | None = None
    downside_probability: float | None = field(default=None, kw_only=True)
    neutral_probability: float | None = field(default=None, kw_only=True)

    def __post_init__(self) -> None:
        if len(self.code) != 6 or not self.code.isdigit():
            raise ValueError("model prediction code is invalid")

    @property
    def has_valid_probability(self) -> bool:
        return ValidReturnProbabilities(self.downside_probability, self.neutral_probability, self.target_probability)

    @property
    def has_valid_rank(self) -> bool:
        return (
            isinstance(self.rank_raw, (float, int))
            and not isinstance(self.rank_raw, bool)
            and math.isfinite(self.rank_raw)
        )


class ModelPredictorPort(Protocol):
    @property
    def profile_id(self) -> ScoringProfileId: ...

    @property
    def model_id(self) -> str: ...

    @property
    def model_hash(self) -> str: ...

    @property
    def feature_ids(self) -> tuple[str, ...]: ...

    @property
    def exposure_contract(self) -> ExposureContract: ...

    @property
    def industry_ids(self) -> tuple[str, ...]: ...

    def predict(self, inputs: Sequence[ModelInput]) -> tuple[ModelPrediction, ...]: ...


@dataclass(frozen=True, slots=True)
class ModelDiagnostics:
    target_probability: float
    signal_score: float | None = None
    downside_probability: float = field(kw_only=True)
    neutral_probability: float = field(kw_only=True)

    def __post_init__(self) -> None:
        if not ValidReturnProbabilities(self.downside_probability, self.neutral_probability, self.target_probability) or (
            self.signal_score is not None and not 0.0 <= self.signal_score <= 100.0
        ):
            raise ValueError("model diagnostics are invalid")


@dataclass(frozen=True, slots=True)
class TomorrowProbability:
    code: str
    probability: float
    downside_probability: float = field(kw_only=True)
    neutral_probability: float = field(kw_only=True)

    def __post_init__(self) -> None:
        if len(self.code) != 6 or not self.code.isdigit():
            raise ValueError("prediction code is invalid")
        if not ValidReturnProbabilities(self.downside_probability, self.neutral_probability, self.probability):
            raise ValueError("invalid_return_probabilities")

    @property
    def signal_score(self) -> float:
        return self.probability * 100.0


@dataclass(frozen=True, slots=True)
class ModelScoreBatch:
    model_version: str
    diagnostics: Mapping[str, ModelDiagnostics | TomorrowProbability]
    predictions: tuple[ModelPrediction | TomorrowProbability, ...]
    missing_codes: tuple[str, ...]
    score_scale: str = WEIGHTED_EVIDENCE_SCORE_SCALE
    score_model_id: str | None = None
    score_contract_hash: str | None = None
    production_authority: bool = True
    rank_population_version: str | None = None
    prediction_target: PredictionTarget | None = None
    # A valid input may still yield an unusable probability. Only the scorer
    # that prepared the actual candidate vectors can report this distinction.
    eligible_input_codes: frozenset[str] | None = field(default=None, kw_only=True)
    # Include prepared reference rows filtered out before directed scoring.
    industry_model_missing_codes: frozenset[str] = field(default=frozenset(), kw_only=True)

    def __post_init__(self) -> None:
        diagnostics = dict(self.diagnostics)
        prediction_codes = tuple(item.code for item in self.predictions)
        forecasts_probability = _predicts_tomorrow_gain(self.prediction_target, self.score_model_id)
        if (
            not self.model_version
            or len(prediction_codes) != len(set(prediction_codes))
            or set(diagnostics) != set(prediction_codes)
            or len(self.missing_codes) != len(set(self.missing_codes))
            or set(self.missing_codes).intersection(prediction_codes)
            or self.rank_population_version == ""
            or any(isinstance(item, TomorrowProbability) != forecasts_probability for item in self.predictions)
            or any(isinstance(item, TomorrowProbability) != forecasts_probability for item in diagnostics.values())
        ):
            raise ValueError("model score batch identity is invalid")
        if self.eligible_input_codes is not None:
            eligible = frozenset(self.eligible_input_codes)
            if not diagnostics.keys() <= eligible <= diagnostics.keys() | set(self.missing_codes):
                raise ValueError("model input eligibility does not match the scored batch")
            object.__setattr__(self, "eligible_input_codes", eligible)
        unavailable = frozenset(self.industry_model_missing_codes)
        if not unavailable.isdisjoint(diagnostics):
            raise ValueError("an industry model cannot be both missing and used for prediction")
        object.__setattr__(self, "industry_model_missing_codes", unavailable)
        object.__setattr__(self, "diagnostics", MappingProxyType(diagnostics))


class IndustryPredictionPort(Protocol):
    def predict(
        self,
        calculate: Callable[[tuple[ModelInput, ...]], tuple[ModelPrediction, ...]],
        groups: tuple[tuple[ModelInput, ...], ...],
    ) -> tuple[tuple[ModelPrediction, ...], ...]: ...


@dataclass(frozen=True)
class ModelScoringContext:
    time_budget_seconds: float | None = None
    input_age_seconds: float = 0.0
    population_features: tuple[FeatureSnapshot, ...] | None = None
    population_identity: str = ""
    industry_prediction: IndustryPredictionPort | None = field(default=None, kw_only=True)

    def __post_init__(self) -> None:
        if (
            (
                self.time_budget_seconds is not None
                and (not math.isfinite(self.time_budget_seconds) or self.time_budget_seconds < 0.0)
            )
            or not math.isfinite(self.input_age_seconds)
            or self.input_age_seconds < 0.0
        ):
            raise ValueError("model scoring context must contain finite non-negative timing values")


class ModelScoringDeadlineError(RuntimeError):
    """The current model batch can no longer finish before its scoring boundary."""


@dataclass(frozen=True)
class ModelComputationStageStatus:
    calculator_group: str
    execution_count: int
    last_duration_ms: float
    cumulative_duration_ms: float

    def __post_init__(self) -> None:
        if (
            not self.calculator_group
            or self.execution_count < 1
            or not math.isfinite(self.last_duration_ms)
            or not math.isfinite(self.cumulative_duration_ms)
            or self.last_duration_ms < 0.0
            or self.cumulative_duration_ms < self.last_duration_ms
        ):
            raise ValueError("model computation stage status is invalid")


@dataclass(frozen=True)
class ModelComputationStatus:
    candidate_count: int = 0
    request_count: int = 0
    cache_hit_count: int = 0
    predictor_batch_count: int = 0
    computed_groups: tuple[str, ...] = ()
    reused_groups: tuple[str, ...] = ()
    stage_durations: tuple[ModelComputationStageStatus, ...] = ()
    freeze_age_ms: float = 0.0
    deadline_abandon_reason: str | None = None

    def __post_init__(self) -> None:
        counts = (self.candidate_count, self.request_count, self.cache_hit_count, self.predictor_batch_count)
        if (
            any(value < 0 for value in counts)
            or self.cache_hit_count > self.request_count
            or len(set(self.computed_groups)) != len(self.computed_groups)
            or len(set(self.reused_groups)) != len(self.reused_groups)
            or set(self.computed_groups).intersection(self.reused_groups)
            or not math.isfinite(self.freeze_age_ms)
            or self.freeze_age_ms < 0.0
            or self.deadline_abandon_reason == ""
        ):
            raise ValueError("model computation status is invalid")


@dataclass(frozen=True)
class ProfileEvidence:
    historical_status: Literal[
        "historical_rejected",
        "historical_unavailable",
        "historical_data_insufficient",
        "historical_validated",
    ]
    historical_failure_reasons: tuple[str, ...]
    activation_basis: Literal["manual_user_override", "trained_artifact"]
    monitoring_mode: Literal["automatic_t1_outcome_settlement"] = "automatic_t1_outcome_settlement"
    automatic_model_update: bool = False
    loss_probability_status: Literal["not_modeled"] = "not_modeled"
    training_anchor: Literal["15:00_close", "15:00_close_proxy", "15:00_point_in_time"] = "15:00_close"
    runtime_anchor: Literal["15:00"] = "15:00"
    point_in_time_parity: bool = False
    production_authority: bool = True
    training_label_cutoff: date | None = None


@dataclass(frozen=True)
class HeadRuntime:
    strategy: Strategy
    predictor: ModelPredictorPort
    evidence: ProfileEvidence


@dataclass(frozen=True)
class LoadedScoringProfile:
    profile_id: ScoringProfileId
    heads: Mapping[Strategy, HeadRuntime]
    publications: tuple[ModelPublicationIdentity, ...] = ()

    def __post_init__(self) -> None:
        heads = dict(self.heads)
        if (
            not heads
            or Strategy.LONG in heads
            or any(strategy is not head.strategy for strategy, head in heads.items())
        ):
            raise ValueError("scoring profile heads are invalid")
        object.__setattr__(self, "heads", MappingProxyType(heads))


@dataclass(frozen=True)
class ScoringHeadRuntimeStatus:
    is_enabled: bool
    profile_id: ScoringProfileId
    model_id: str
    model_hash: str
    scoring_version: str
    activation_basis: Literal["manual_user_override", "trained_artifact"]
    historical_status: Literal[
        "historical_rejected",
        "historical_unavailable",
        "historical_data_insufficient",
        "historical_validated",
    ]
    historical_failure_reasons: tuple[str, ...]
    monitoring_mode: Literal["automatic_t1_outcome_settlement"]
    automatic_model_update: bool
    loss_probability_status: Literal["not_modeled"]
    computation: ModelComputationStatus = ModelComputationStatus()
    training_anchor: Literal["15:00_close", "15:00_close_proxy", "15:00_point_in_time"] = "15:00_close"
    runtime_anchor: Literal["15:00"] = "15:00"
    point_in_time_parity: bool = False
    score_scale: str = WEIGHTED_EVIDENCE_SCORE_SCALE
    production_authority: bool = True
    training_label_cutoff: date | None = None
    prediction_inflight_count: int = 0
    prediction_target: PredictionTarget | None = None

    @property
    def predicts_tomorrow_gain(self) -> bool:
        return _predicts_tomorrow_gain(self.prediction_target, self.model_id)


def _predicts_tomorrow_gain(target: PredictionTarget | None, model_id: str | None) -> bool:
    if target is not None:
        return target.strategy is Strategy.TOMORROW
    return model_id == TOMORROW_CLOSE_GAIN_TARGET


@dataclass(frozen=True)
class ScoringProfileRuntimeStatus:
    profile_id: ScoringProfileId
    heads: Mapping[Strategy, ScoringHeadRuntimeStatus]
    maintenance: tuple[HeadTrainingStatus, ...] = ()

    def __post_init__(self) -> None:
        heads = dict(self.heads)
        if (
            not heads
            or Strategy.LONG in heads
            or any(strategy.value not in {"tomorrow", "d25"} for strategy in heads)
            or any(status.profile_id != self.profile_id for status in heads.values())
        ):
            raise ValueError("scoring profile runtime heads are invalid")
        object.__setattr__(self, "heads", MappingProxyType(heads))

    @property
    def production_authority(self) -> bool:
        return all(head.production_authority for head in self.heads.values())


class ScoringCapabilityPort(Protocol):
    @property
    def history_required_sessions(self) -> int: ...

    def is_input_eligible(self, feature: FeatureSnapshot) -> bool: ...

    def score(
        self,
        features: Sequence[FeatureSnapshot],
        *,
        context: ModelScoringContext | None = None,
    ) -> ModelScoreBatch: ...

    def status(self) -> ScoringHeadRuntimeStatus: ...


class ModelScoringPort(Protocol):
    def uses_model(self, strategy: Strategy) -> bool: ...

    def history_required_sessions(self, strategy: Strategy) -> int: ...

    def is_input_eligible(self, strategy: Strategy, feature: FeatureSnapshot) -> bool: ...

    def score(
        self,
        strategy: Strategy,
        features: Sequence[FeatureSnapshot],
        *,
        context: ModelScoringContext | None = None,
    ) -> ModelScoreBatch | None: ...

    def status(self) -> ScoringProfileRuntimeStatus | None: ...


__all__ = [
    "IndustryPredictionPort",
    "HeadRuntime",
    "LoadedScoringProfile",
    "ModelDiagnostics",
    "ModelComputationStageStatus",
    "ModelComputationStatus",
    "ModelInput",
    "ModelScoreBatch",
    "ModelPrediction",
    "ModelPredictorPort",
    "ModelScoringPort",
    "ModelScoringContext",
    "ModelScoringDeadlineError",
    "ProfileEvidence",
    "ScoringCapabilityPort",
    "ScoringHeadRuntimeStatus",
    "ScoringProfileRuntimeStatus",
]
