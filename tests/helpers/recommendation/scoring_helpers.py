from __future__ import annotations

import time
from collections.abc import Callable

from trader.recommendation.application.d25.v2.plan import V2_D25_PLAN
from trader.recommendation.application.d25.v3.plan import V3_D25_PLAN
from trader.recommendation.application.d25.v5.plan import V5_D25_PLAN
from trader.recommendation.application.pipeline.local_score.model_scoring import (
    ProductionModelScoringService,
    SharedModelFeatureCache,
)
from trader.recommendation.application.ports.loaded_profile import (
    HeadRuntime,
    LoadedScoringProfile,
    ModelPredictorPort,
    ProfileEvidence,
)
from trader.recommendation.domain.outcomes.prediction_target import PredictionTarget
from trader.recommendation.domain.publication.models import Strategy
from trader.recommendation.domain.scoring.residualization import ExposureContract

BOARD_AMOUNT_EXPOSURE_FIXTURE = ExposureContract(("market", "board", "log_average_amount_20d"))


def BuildCrossSectionalScorer(
    profile: LoadedScoringProfile,
    strategy: Strategy,
    *,
    monotonic: Callable[[], float] = time.perf_counter,
    shared_features: SharedModelFeatureCache | None = None,
    prediction_target: PredictionTarget | None = None,
    history_sessions: int = 36,
) -> ProductionModelScoringService:
    return ProductionModelScoringService(
        profile, strategy, plan={"v2": V2_D25_PLAN, "v3": V3_D25_PLAN, "v5": V5_D25_PLAN}[profile.profile_id],
        history_sessions=history_sessions if profile.profile_id == "v2" and strategy is Strategy.D25 else 61,
        monotonic=monotonic, shared_features=shared_features, prediction_target=prediction_target,
    )


def BuildTestProfile(
    predictor: ModelPredictorPort,
    strategy: Strategy = Strategy.TOMORROW,
) -> LoadedScoringProfile:
    return LoadedScoringProfile(
        profile_id=predictor.profile_id,
        heads={
            strategy: HeadRuntime(
                strategy,
                predictor,
                ProfileEvidence("historical_unavailable", (), "manual_user_override"),
            )
        },
    )
