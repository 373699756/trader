"""Construct the configured immutable scoring profile at the composition boundary."""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
from typing import Literal

from trader.infra.serialization.canonical import ContentHash
from trader.recommendation.application.d25.v1.scoring import V1ScoringService
from trader.recommendation.application.d25.v2.plan import V2_D25_PLAN
from trader.recommendation.application.d25.v3.plan import V3_D25_PLAN
from trader.recommendation.application.d25.v5.plan import V5_D25_PLAN
from trader.recommendation.application.pipeline.local_score.model_capability import PublishedModelScoringService
from trader.recommendation.application.pipeline.local_score.model_router import ModelScoringRouter
from trader.recommendation.application.pipeline.local_score.model_scoring import (
    ProductionModelScoringService,
    SharedModelFeatureCache,
)
from trader.recommendation.application.pipeline.local_score.tomorrow_probability import TomorrowProbabilityCapability
from trader.recommendation.application.pipeline.local_score.unavailable_model import UnavailableModelCapability
from trader.recommendation.application.ports.loaded_profile import LoadedScoringProfile, ScoringCapabilityPort
from trader.recommendation.application.tomorrow.v1.plan import V1_TOMORROW_PLAN
from trader.recommendation.application.tomorrow.v2.plan import V2_TOMORROW_PLAN
from trader.recommendation.application.tomorrow.v3.plan import V3_TOMORROW_PLAN
from trader.recommendation.application.tomorrow.v5.plan import V5_TOMORROW_PLAN
from trader.recommendation.domain.market.feature_contracts import BuildV2D25Features
from trader.recommendation.domain.market.tomorrow_probability import TomorrowProbabilityPredictorPort
from trader.recommendation.domain.outcomes.prediction_target import PredictionTarget
from trader.recommendation.domain.publication.models import Strategy
from trader.recommendation.domain.scoring.profile_identity import D25_MODEL_IDS, ScoringProfileId
from trader.training.domain.model_publication import HeadTrainingStatus
from trader.training.infra.model_bundles.profile_publication import ProfilePublicationBusyError

ModelLoadFailure = Literal[
    "missing", "corrupt", "publication_busy", "dependency_missing",
    "d25_target_model_missing", "d25_target_model_invalid",
]

_TOMORROW_PLANS = {
    "v1": V1_TOMORROW_PLAN, "v2": V2_TOMORROW_PLAN, "v3": V3_TOMORROW_PLAN, "v5": V5_TOMORROW_PLAN,
}
_D25_CROSS_SECTIONAL_PLANS = {"v2": V2_D25_PLAN, "v3": V3_D25_PLAN, "v5": V5_D25_PLAN}


def BuildProfileScoring(
    profile_id: ScoringProfileId,
    loaded: LoadedScoringProfile | None,
    *,
    history_sessions: int,
    model_failure: str,
    maintenance: Callable[[], tuple[HeadTrainingStatus, ...]] | None,
    tomorrow_target: PredictionTarget,
    d25_target: PredictionTarget,
    tomorrow_predictor: TomorrowProbabilityPredictorPort | None = None,
) -> PublishedModelScoringService:
    """Construct two independent in-memory capabilities for the configured profile."""
    if d25_target.strategy is not Strategy.D25:
        raise ValueError("D25 scoring requires a D25 prediction target")
    if loaded is not None and (loaded.profile_id != profile_id or set(loaded.heads) != {Strategy.D25}):
        raise ValueError("production scoring requires a D25-only target artifact")
    if loaded is not None and loaded.heads[Strategy.D25].predictor.model_id != D25_MODEL_IDS[profile_id]:
        raise ValueError("D25 model identity does not match the scoring profile")
    return PublishedModelScoringService(
        ModelScoringRouter(profile_id, {
            Strategy.TOMORROW: TomorrowProbabilityCapability(_TOMORROW_PLANS[profile_id], tomorrow_predictor, tomorrow_target),
            Strategy.D25: _d25_capability(
                profile_id, loaded, SharedModelFeatureCache(),
                history_sessions, model_failure, d25_target,
            ),
        }),
        maintenance=maintenance,
    )


def _d25_capability(
    profile: ScoringProfileId,
    loaded: LoadedScoringProfile | None,
    shared: SharedModelFeatureCache,
    history_sessions: int,
    failure: str,
    target: PredictionTarget,
) -> ScoringCapabilityPort:
    if loaded is None:
        return UnavailableModelCapability(profile, history_sessions, failure, target)
    if profile == "v1":
        return V1ScoringService(
            loaded, Strategy.D25, content_hash=ContentHash, prediction_target=target,
        )
    return ProductionModelScoringService(
        loaded, Strategy.D25, plan=_D25_CROSS_SECTIONAL_PLANS[profile], history_sessions=history_sessions,
        shared_features=shared, prediction_target=target,
    )


class ScoringModelsUnavailableError(RuntimeError):
    """An expected model failure closes admission without blocking Web."""

    def __init__(self, reason: ModelLoadFailure) -> None:
        self.reason = reason
        self.code = reason if reason.startswith("d25_target_model_") else f"production_model_{reason}"
        super().__init__(self.code)


class ScoringModelsMissingError(ScoringModelsUnavailableError):
    """The selected profile has no published D25 target model."""

    def __init__(self) -> None:
        super().__init__("missing")


def LoadProductionD25Profile(
    model_root: Path, profile_id: ScoringProfileId, target: PredictionTarget, *, history_sessions: int,
) -> LoadedScoringProfile:
    """Load the current D25 model and classify expected startup failures."""
    from trader.training.infra.d25.probability_model import (
        D25ProbabilityModelInvalidError,
        D25ProbabilityModelMissingError,
        LoadD25ScoringProfile,
    )

    try:
        loaded = LoadD25ScoringProfile(model_root, profile_id, target)
        if profile_id == "v2" and (
            loaded.heads[Strategy.D25].predictor.feature_ids != BuildV2D25Features(history_sessions).model.names
        ):
            raise D25ProbabilityModelInvalidError("d25_v2_feature_contract_mismatch")
        return loaded
    except D25ProbabilityModelMissingError as exc:
        raise ScoringModelsUnavailableError("d25_target_model_missing") from exc
    except D25ProbabilityModelInvalidError as exc:
        raise ScoringModelsUnavailableError("d25_target_model_invalid") from exc
    except FileNotFoundError as exc:
        raise ScoringModelsMissingError() from exc
    except ImportError as exc:
        raise ScoringModelsUnavailableError("dependency_missing") from exc
    except ProfilePublicationBusyError as exc:
        raise ScoringModelsUnavailableError("publication_busy") from exc
    except (OSError, TypeError, ValueError, RuntimeError) as exc:
        raise ScoringModelsUnavailableError("corrupt") from exc


__all__ = [
    "BuildProfileScoring",
    "LoadProductionD25Profile",
    "ModelLoadFailure",
    "ScoringModelsMissingError",
    "ScoringModelsUnavailableError",
]
