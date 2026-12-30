"""Batched D25 inference keeps one target model and restores input order."""

from dataclasses import dataclass

import numpy as np
import pytest

from trader.recommendation.application.ports.loaded_profile import ModelInput
from trader.training.domain.probability_calibration import ProbabilityCalibration
from trader.training.infra.d25.probability_model import _D25Predictor


@dataclass(frozen=True)
class _ProbabilityModel:
    profile: str
    features: tuple[str, ...] = ("qfq_return_3d",)
    calibration: ProbabilityCalibration = ProbabilityCalibration(
        "fitted", 1.0, 0.0, 1.0, 40, 20, 0.5, False,
        ProbabilityCalibration("fitted", 1.0, 0.0, 1.0, 20, 10, 0.5, False),
    )


@pytest.mark.parametrize("profile", ("v2", "v3"))
def test_batch_prediction_preserves_input_order_and_calibrates_the_same_raw_score(profile):
    calls = []

    def model(rows):
        calls.append(tuple(row.code for row in rows))
        raw = np.array([row.alpha_features[0] for row in rows])
        if profile == "v3":
            return raw
        other = np.full(len(raw), np.log(0.5))
        return np.column_stack((other, other, raw))

    models = {"": model} if profile == "v3" else {"bank": model, "energy": model}
    predictor = _D25Predictor(_ProbabilityModel(profile), "a" * 64, models)
    inputs = tuple(
        ModelInput(f"{index:06d}", (float(index - 2),), "bank" if index % 2 == 0 else "energy")
        for index in range(513)
    )
    actual = predictor.predict(inputs)
    assert len(calls) == 3 and max(map(len, calls)) == 256
    assert tuple(row.code for row in actual) == tuple(row.code for row in inputs)
    for source, result in zip(inputs, actual, strict=True):
        raw = source.alpha_features[0]
        assert result.target_probability == pytest.approx(1.0 / (1.0 + np.exp(-raw)))
        assert result.downside_probability + result.neutral_probability + result.target_probability == pytest.approx(1)
        assert result.rank_raw == (raw if profile == "v3" else None)


@pytest.mark.parametrize("profile", ("v2", "v3"))
@pytest.mark.parametrize("failure", ("duplicate", "width", "industry"))
def test_invalid_batches_fail_before_native_prediction(profile, failure):
    def unexpected(rows):
        raise AssertionError("invalid batch reached inference")

    predictor = _D25Predictor(_ProbabilityModel(profile), "a" * 64, {"" if profile == "v3" else "bank": unexpected})
    first = ModelInput("600000", (1.0,), "bank")
    other = ModelInput(
        "600000" if failure == "duplicate" else "600001",
        (0.0, 1.0) if failure == "width" else (0.0,),
        "" if failure == "industry" else "bank",
    )
    with pytest.raises(ValueError, match="unique codes|input_invalid"):
        predictor.predict((first, other))


def test_v3_nonfinite_scores_do_not_turn_into_extreme_probabilities():
    predictor = _D25Predictor(_ProbabilityModel("v3"), "a" * 64, {"": lambda rows: np.array([np.inf, 0.0, -np.inf])})
    actual = predictor.predict(tuple(ModelInput(f"60000{i}", (1.0,), "bank") for i in range(3)))
    assert tuple(row.rank_raw for row in actual) == (None, 0.0, None)
    assert tuple(row.target_probability for row in actual) == (None, 0.5, None)
    assert tuple(row.downside_probability for row in actual) == (None, 0.25, None)
    assert tuple(row.neutral_probability for row in actual) == (None, 0.25, None)
