"""Synthetic V1 return folds with a suspended miss and a separate calibration period."""

from dataclasses import replace

import numpy as np
import pytest

from tests.training.study_settings import StudySettingsFixture
from trader.recommendation.domain.outcomes.prediction_target import PredictionTarget
from trader.recommendation.domain.publication.models import Strategy
from trader.training.domain.evaluation.return_study import ReturnCandidate
from trader.training.domain.evaluation.study_local import LOCAL_FACTORS
from trader.training.infra.research.return_models import FitReturnModels
from trader.training.infra.research.study_algorithms import StudyAlgorithmUnavailableError
from trader.training.infra.research.study_fit import AllocateStudyMatrix, StudyFoldInputs
from trader.training.infra.research.study_scoring import StudyFittingSettings


def _candidate(strategy: Strategy) -> ReturnCandidate:
    return ReturnCandidate(
        "v1",
        PredictionTarget(strategy, 500 if strategy is Strategy.TOMORROW else 100),
        "daily_return",
        2,
        LOCAL_FACTORS,
    )


def _fold(candidate: ReturnCandidate, suspended_value: float = 500.0) -> StudyFoldInputs:
    # Only Tomorrow retains a confirmed suspension as a binary miss.
    suspended = (suspended_value,) if candidate.target.strategy is Strategy.TOMORROW else ()
    fit_end = 4 + len(suspended)
    matrix = AllocateStudyMatrix(fit_end + 6, candidate)
    matrix.dates[:fit_end] = [0, 0] + [1] * (fit_end - 2)
    matrix.dates[fit_end:] = [7, 13, 14, 20, 20, 20]
    matrix.features[:] = (0, 4, 0.5, 2)
    matrix.features[:, 0] = [10, 10, 30, 30, *suspended, -100, 10, 30, 0, 20, 30]
    matrix.labels[:fit_end] = [0, 0, 1, 1] + [0] * len(suspended)
    matrix.labels[fit_end:fit_end + 3] = [0, 0, 1]
    matrix.returns_pct[:4] = [-2, -2, 6, 6]
    matrix.returns_pct[fit_end] = -20
    inputs = StudyFoldInputs.from_matrix(
        matrix,
        fit_end=fit_end,
        early_end=fit_end + 1,
        calibration_end=fit_end + 3,
        cursor=fit_end + 6,
        evaluation=(),
        industry_names=(),
        weights=None,
        history_seconds=0,
        feature_seconds=0,
        cpu_start=0,
    )
    inputs.freeze()
    return inputs


def _settings(penalty: float, minimum_rows: int = 4) -> StudyFittingSettings:
    settings = StudySettingsFixture()
    return replace(
        settings,
        research=replace(settings.research, calibration_sessions=2, ridge_penalty=penalty),
        v1=replace(settings.v1, minimum_training_rows=minimum_rows),
    )


@pytest.mark.parametrize("strategy", (Strategy.TOMORROW, Strategy.D25))
def test_only_settled_fit_rows_define_scale_and_ridge_leaves_intercept_unpenalized(strategy: Strategy) -> None:
    candidate = _candidate(strategy)
    inputs = _fold(candidate)
    linear, ridge = FitReturnModels(candidate, inputs, _settings(4), lambda: None)
    assert (linear.model, ridge.model) == ("linear", "ridge")
    assert linear.hit_rows == (5 if strategy is Strategy.TOMORROW else 4)
    assert (linear.return_rows, linear.calibration_rows) == (4, 2)
    assert linear.factors == ridge.factors == LOCAL_FACTORS
    # Training z-scores are -1, -1, 1, 1. The centered slope is 4 and the intercept is 2.
    np.testing.assert_allclose(linear.order_values, [-6, 2, 6])
    np.testing.assert_allclose(ridge.order_values, [-2, 2, 4])
    np.testing.assert_array_equal(linear.probabilities, ridge.probabilities)
    assert np.all((linear.probabilities >= 0) & (linear.probabilities <= 1))

    same_linear, stronger = FitReturnModels(candidate, inputs, _settings(12), lambda: None)
    np.testing.assert_allclose(stronger.order_values, [0, 2, 3], atol=1e-12)
    np.testing.assert_array_equal(same_linear.order_values, linear.order_values)
    np.testing.assert_array_equal(stronger.probabilities, linear.probabilities)


def test_suspended_miss_informs_logistic_only() -> None:
    candidate = _candidate(Strategy.TOMORROW)
    settings = _settings(4)
    expected = FitReturnModels(candidate, _fold(candidate), settings, lambda: None)
    changed = FitReturnModels(candidate, _fold(candidate, suspended_value=20), settings, lambda: None)
    for before, after in zip(expected, changed, strict=True):
        np.testing.assert_array_equal(before.order_values, after.order_values)
        assert not np.allclose(before.probabilities, after.probabilities)


def test_suspended_miss_cannot_satisfy_the_minimum_return_training_rows() -> None:
    candidate = _candidate(Strategy.TOMORROW)
    with pytest.raises(StudyAlgorithmUnavailableError, match="return_linear_training_rows_insufficient"):
        FitReturnModels(candidate, _fold(candidate), _settings(4, minimum_rows=5), lambda: None)
