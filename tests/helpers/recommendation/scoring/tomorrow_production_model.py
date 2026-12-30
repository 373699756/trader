from __future__ import annotations

from collections.abc import Sequence
from dataclasses import replace
from datetime import datetime
from zoneinfo import ZoneInfo

from tests.helpers.recommendation.scoring_helpers import (
    BOARD_AMOUNT_EXPOSURE_FIXTURE,
    BuildCrossSectionalScorer,
    BuildTestProfile,
)
from tests.helpers.recommendation.scoring.class_probabilities import PredictionFixture
from trader.recommendation.application.pipeline.local_score.model_scoring import ProductionModelScoringService
from trader.recommendation.application.ports.loaded_profile import ModelInput, ModelPrediction, ModelPredictorPort
from trader.recommendation.domain.market.models import FeatureSnapshot
from trader.recommendation.domain.publication.models import Strategy
from trader.recommendation.domain.scoring.profile_identity import ScoringProfileId

NOW = datetime(2026, 8, 31, 14, 50, tzinfo=ZoneInfo("Asia/Shanghai"))



def BuildTomorrowModelService(predictor: ModelPredictorPort) -> ProductionModelScoringService:
    return BuildCrossSectionalScorer(
        BuildTestProfile(predictor),
        Strategy.TOMORROW,
    )


def BuildStrategyModelService(predictor: ModelPredictorPort, strategy: Strategy) -> ProductionModelScoringService:
    return BuildCrossSectionalScorer(
        BuildTestProfile(predictor, strategy),
        strategy,
    )


class TomorrowModelPredictor:
    profile_id: ScoringProfileId = "v2"
    model_id = "daily_reconstructible_ensemble"
    model_hash = "a" * 64
    feature_ids: tuple[str, ...] = (
        "qfq_return_1d",
        "qfq_return_3d",
        "qfq_return_5d",
        "qfq_residual_momentum_20d_skip5",
        "qfq_residual_momentum_40d_skip5",
        "qfq_residual_momentum_60d_skip5",
    )
    exposure_contract = BOARD_AMOUNT_EXPOSURE_FIXTURE
    industry_ids: tuple[str, ...] = ()

    def predict(self, inputs: Sequence[ModelInput]) -> tuple[ModelPrediction, ...]:
        return tuple(
            PredictionFixture(
                code=item.code,
                target_probability=0.006 + item.alpha_features[0],
                rank_raw=item.alpha_features[0] if self.profile_id == "v3" else None,
            )
            for item in inputs
        )


def BuildModelFeature(feature: FeatureSnapshot, *, offset: float, amihud: float) -> FeatureSnapshot:
    values = dict(feature.values)
    values.update(
        {
            "qfq_return_1d": 0.01 + offset,
            "qfq_return_3d": 0.02 + offset,
            "qfq_return_5d": 0.03 + offset,
            "qfq_momentum_20d_skip5": 0.04 + offset,
            "qfq_momentum_35d_skip5": 0.045 + offset,
            "qfq_momentum_40d_skip5": 0.05 + offset,
            "qfq_momentum_60d_skip5": 0.06 + offset,
            "qfq_amihud_20d": amihud,
            "qfq_average_amount_20d": 100_000_000.0 + offset * 1_000_000.0,
        }
    )
    return replace(feature, values=values, history_days=61)
