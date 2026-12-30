"""Calibration checks use synthetic score columns and no model training."""

from unittest.mock import Mock

import numpy as np
import pytest

from tests.training.study_settings import StudySettingsFixture
from trader.training.infra import probability_calibration
from trader.training.infra.research.study_algorithms import StudyAlgorithmUnavailableError
from trader.training.infra.research.study_calibration import CalibrateStudyScores


def _check() -> None:
    pass


@pytest.mark.parametrize("method,rows", (("production", 20), ("logistic_20", 20), ("logistic_60", 60), ("logistic_120", 120)))
def test_independent_logistic_reports_observed_slope_and_preserves_missing_scores(
    method: str, rows: int, monkeypatch: pytest.MonkeyPatch,
) -> None:
    scores = np.linspace(-1, 1, rows)
    labels = (scores < 0).astype(np.int8)
    native = Mock(return_value=(0.0, np.array([-2.0])))
    monkeypatch.setattr(probability_calibration, "FitBinaryLogistic", native)
    result = CalibrateStudyScores(method, scores, labels, np.array([-2.0, np.nan, 0.0, 2.0]), _check, StudySettingsFixture().research)
    native.assert_called_once()
    assert result.method == method and result.rows == rows and not result.constant
    assert result.raw_slope == -2 and result.slope == 1
    assert np.isnan(result.probabilities[1])
    assert 0 < result.probabilities[0] < result.probabilities[2] == 0.5 < result.probabilities[3] < 1


def test_isotonic_merges_ties_then_pools_reversals_with_observation_weights() -> None:
    scores = np.repeat(np.array([0.0, 1.0, 2.0, 3.0]), [20, 20, 60, 20])
    labels = np.repeat(np.array([0, 1, 0, 1], dtype=np.int8), [20, 20, 60, 20])
    # The first tie contains mixed observations. Its empirical rate is independent of row order.
    labels[0] = 1
    observations = np.array([-1.0, 0.0, 0.5, 1.0, 1.0, 1.5, 2.0, 3.0, 4.0, np.nan])
    result = CalibrateStudyScores("isotonic", scores[::-1], labels[::-1], observations, _check, StudySettingsFixture().research)
    assert result.method == "isotonic" and result.rows == 120 and not result.constant
    assert result.raw_slope is None and result.slope is None
    np.testing.assert_allclose(result.probabilities, [0.05, 0.05, 0.15, 0.25, 0.25, 0.25, 0.25, 1.0, 1.0, np.nan])
    again = CalibrateStudyScores("isotonic", scores, labels, observations, _check, StudySettingsFixture().research)
    np.testing.assert_array_equal(result.probabilities, again.probabilities)


def test_constant_scores_do_not_invent_a_ranking() -> None:
    result = CalibrateStudyScores(
        "isotonic", np.ones(120), np.tile(np.array([1, 0, 0], dtype=np.int8), 40), np.array([-1.0, 2.0]), _check, StudySettingsFixture().research,
    )
    assert result.constant
    np.testing.assert_allclose(result.probabilities, [1 / 3, 1 / 3])


@pytest.mark.parametrize("method", ("production", "isotonic"))
def test_invalid_calibration_inputs_and_absent_predictions_are_not_silently_filled(method: str) -> None:
    scores = np.arange(120, dtype=np.float64)
    labels = np.tile(np.array([0, 1], dtype=np.int8), 60)
    evaluation = np.array([0.0, 1.0])
    with pytest.raises(StudyAlgorithmUnavailableError, match="rows_insufficient"):
        CalibrateStudyScores(method, scores[:2], labels[:2], evaluation, _check, StudySettingsFixture().research)
    with pytest.raises(StudyAlgorithmUnavailableError, match="single_class"):
        CalibrateStudyScores(method, scores, np.zeros_like(labels), evaluation, _check, StudySettingsFixture().research)
    with pytest.raises(StudyAlgorithmUnavailableError, match="uncovered"):
        CalibrateStudyScores(method, scores, labels, np.array([np.nan]), _check, StudySettingsFixture().research)
    with pytest.raises(StudyAlgorithmUnavailableError, match="inputs_invalid"):
        CalibrateStudyScores(method, scores, labels, np.array([np.inf, 1.0]), _check, StudySettingsFixture().research)
    with pytest.raises(StudyAlgorithmUnavailableError, match="inputs_invalid"):
        CalibrateStudyScores(method, scores, -labels, evaluation, _check, StudySettingsFixture().research)
    with pytest.raises(InterruptedError):
        CalibrateStudyScores(method, scores, labels, evaluation, Mock(side_effect=InterruptedError), StudySettingsFixture().research)
    for invalid in (np.nan, np.inf, -np.inf):
        scores[0] = invalid
        with pytest.raises(StudyAlgorithmUnavailableError, match="inputs_invalid"):
            CalibrateStudyScores(method, scores, labels, evaluation, _check, StudySettingsFixture().research)
