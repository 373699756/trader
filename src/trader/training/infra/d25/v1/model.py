"""D25 V1 market-wide multinomial logistic fit on matured returns."""

from collections.abc import Callable, Sequence
from dataclasses import dataclass

import numpy as np

from trader.recommendation.application.ports.loaded_profile import ModelInput
from trader.training.infra.d25.model_fields import ParseD25ModelFields, ParseD25ModelVector
from trader.training.infra.logistic_fitting import FitMulticlassLogistic

ALGORITHM = "multinomial_logistic"


@dataclass(frozen=True, slots=True)
class D25LogisticModel:
    means: tuple[float, ...]
    scales: tuple[float, ...]
    intercept: tuple[float, ...]
    weights: tuple[tuple[float, ...], ...]


def FitD25Logistic(
    features: np.ndarray, labels: np.ndarray, penalty: float, check: Callable[[], None],
) -> tuple[D25LogisticModel, Callable[[np.ndarray], np.ndarray]]:
    means = features.mean(axis=0)
    scale = features.std(axis=0)
    scales = np.where(scale > 1e-12, scale, 1.0)
    intercept, weights = FitMulticlassLogistic((features - means) / scales, labels, penalty, check)

    def predict(features: np.ndarray) -> np.ndarray:
        return np.asarray(intercept + (features - means) / scales @ weights)

    return D25LogisticModel(tuple(means), tuple(scales), tuple(intercept), tuple(map(tuple, weights))), predict


def DecodeD25Logistic(value: object, width: int) -> D25LogisticModel:
    raw = ParseD25ModelFields(value, {"means", "scales", "intercept", "weights"})
    means, scales = ParseD25ModelVector(raw["means"], width), ParseD25ModelVector(raw["scales"], width)
    if min(scales) <= 0:
        raise ValueError("d25_probability_transform_invalid")
    weights = raw["weights"]
    if not isinstance(weights, list) or len(weights) != width:
        raise ValueError("d25_probability_vector_invalid")
    return D25LogisticModel(
        means, scales, ParseD25ModelVector(raw["intercept"], 3),
        tuple(ParseD25ModelVector(vector, 3) for vector in weights),
    )


def LoadD25LogisticScorer(model: D25LogisticModel) -> Callable[[Sequence[ModelInput]], np.ndarray]:
    means, scales, weights = np.asarray(model.means), np.asarray(model.scales), np.asarray(model.weights)

    def scores(items: Sequence[ModelInput]) -> np.ndarray:
        values = np.asarray([item.alpha_features for item in items])
        return np.asarray(model.intercept + (values - means) / scales @ weights)

    return scores
