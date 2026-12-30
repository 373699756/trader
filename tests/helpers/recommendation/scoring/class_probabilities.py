"""Synthetic three-class fixtures for tests that vary only the target class."""

from trader.recommendation.application.ports.loaded_profile import ModelPrediction
from trader.recommendation.domain.market.return_probabilities import ReturnProbabilities


def PredictionFixture(code: str, target_probability: float | None, rank_raw: float | None = None) -> ModelPrediction:
    half = None if target_probability is None else (1 - target_probability) / 2
    return ModelPrediction(
        code, target_probability, rank_raw, downside_probability=half, neutral_probability=half,
    )


def ProbabilityFixture(target: float) -> ReturnProbabilities:
    half = (1 - target) / 2
    return ReturnProbabilities(half, half, target)
