"""V5 consumes sequences while retaining the production prediction/cost contract."""

from collections.abc import Sequence

from tests.helpers.recommendation.scoring.tomorrow_production_model import TomorrowModelPredictor
from tests.helpers.recommendation.scoring.class_probabilities import PredictionFixture
from trader.recommendation.application.ports.loaded_profile import ModelInput, ModelPrediction


class SequencePredictor(TomorrowModelPredictor):
    profile_id = "v5"
    model_id = "v5_industry_tra"
    predicted = 0.02
    calls = 0

    def predict(self, inputs: Sequence[ModelInput]) -> tuple[ModelPrediction, ...]:
        self.calls += 1
        assert all(item.sequence is not None for item in inputs)
        return tuple(PredictionFixture(item.code, self.predicted) for item in inputs)
