"""The independent V2 downside head never consumes blind outcomes or substitutes missing prices."""

from dataclasses import asdict
from math import inf, nextafter
from unittest.mock import Mock

import numpy as np
import pytest

from scripts.training.models import tomorrow_downside as study
from tests.training.study_settings import StudySettingsFixture
from trader.recommendation.domain.publication.models import Strategy
from trader.training.infra.research.study_algorithms import StudyAlgorithmUnavailableError, StudyMatrix


def _part(start: int) -> StudyMatrix:
    return StudyMatrix(
        np.zeros((3, 6), dtype=np.float32), np.array([1, -1, 0], dtype=np.int8),
        np.array([-5, np.nan, -5], dtype=np.float32), np.full(3, start, dtype=np.int32),
        np.zeros(3, dtype=np.int32), np.zeros(3, dtype=np.int8),
    )


def _prediction() -> StudyMatrix:
    return StudyMatrix(
        np.zeros((63, 6), dtype=np.float32), np.full(63, -1, dtype=np.int8),
        np.full(63, np.nan, dtype=np.float32), np.repeat(np.array([*range(12, 32), 37], dtype=np.int32), 3),
        np.zeros(63, dtype=np.int32), np.zeros(63, dtype=np.int8),
    )


def test_downside_label_uses_original_precision_and_keeps_unpriced_rows_unknown() -> None:
    assert [study.DownsideLabel(x) for x in (None, nextafter(-5, -inf), -5.0, nextafter(-5, inf))] == [-1, 1, 1, 0]
    with pytest.raises(StudyAlgorithmUnavailableError, match="downside_return_invalid"):
        study.DownsideLabel(float("nan"))


def test_downside_fit_and_calibration_use_only_covered_rows_and_return_only_evaluation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    scores = np.tile([1.0, 0.0, -1.0], 21)
    fit = Mock(return_value=scores)
    monkeypatch.setattr(study, "FitStudyScores", fit)
    prediction = _prediction()
    labels = np.tile(_part(0).labels, 20)
    result = study.FitDownside(_part(0), _part(6), prediction, labels, lambda: None, settings=StudySettingsFixture())
    assert fit.call_args.args[:3] == ("v2", Strategy.TOMORROW, "lightgbm")
    for part in fit.call_args.args[3:5]:
        assert part.labels.tolist() == [1, 0] and part.returns_pct.tolist() == [-5.0, -5.0]
    assert fit.call_args.args[5] is prediction and np.all(prediction.labels == -1)
    assert asdict(result.receipt)["calibration"] == {"rows": 60, "known": 40, "losses": 20, "dates": 20}
    high, middle, low = result.probabilities
    assert 1 >= high > middle > low >= 0
    assert not result.probabilities.flags.writeable


def test_downside_refuses_leaks_empty_days_and_invalid_predictions(monkeypatch: pytest.MonkeyPatch) -> None:
    fit = Mock(return_value=np.full(63, np.nan))
    monkeypatch.setattr(study, "FitStudyScores", fit)
    labels = np.tile(_part(0).labels, 20)
    prediction = _prediction()
    prediction.labels[-1] = 0
    with pytest.raises(StudyAlgorithmUnavailableError, match="downside_blind_prediction_invalid"):
        study.FitDownside(_part(0), _part(6), prediction, labels, lambda: None, settings=StudySettingsFixture())
    labels[:3] = -1
    with pytest.raises(StudyAlgorithmUnavailableError, match="downside_date_uncovered"):
        study.FitDownside(_part(0), _part(6), _prediction(), labels, lambda: None, settings=StudySettingsFixture())
    fit.assert_not_called()
    labels[:3] = [1, 0, -1]
    for start, early in ((1, 6), (0, 7)):
        with pytest.raises(StudyAlgorithmUnavailableError, match="downside_fitting_dates_invalid"):
            study.FitDownside(_part(start), _part(early), _prediction(), labels, lambda: None, settings=StudySettingsFixture())
    fit.assert_not_called()
    with pytest.raises(StudyAlgorithmUnavailableError, match="downside_scores_invalid"):
        study.FitDownside(_part(0), _part(6), _prediction(), labels, lambda: None, settings=StudySettingsFixture())
