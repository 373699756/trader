"""Independent next-session loss probabilities for the Tomorrow V2 development comparison."""

from collections.abc import Callable
from dataclasses import dataclass
from math import isfinite

import numpy as np
from numpy.typing import NDArray

from trader.recommendation.domain.publication.models import Strategy
from trader.training.domain.evaluation.study_schedule import StudyCalibrationDays
from trader.training.infra.research.study_algorithms import StudyAlgorithmUnavailableError, StudyMatrix
from trader.training.infra.research.study_calibration import CalibrateStudyScores
from trader.training.infra.research.study_scoring import FitStudyScores, StudyFittingSettings


def DownsideLabel(realized: float | None) -> int:
    """Classify percentage points before conversion to the study matrix's float32 column."""
    if realized is None:
        return -1
    if not isfinite(realized):
        raise StudyAlgorithmUnavailableError("downside_return_invalid")
    return int(realized <= -5.0)


@dataclass(frozen=True, slots=True)
class _Sample:
    rows: int
    known: int
    losses: int
    dates: int


@dataclass(frozen=True, slots=True)
class DownsideReceipt:
    fitting: _Sample
    early: _Sample
    calibration: _Sample
    evaluation_rows: int
    predicted_rows: int
    method: str
    raw_slope: float | None
    slope: float | None
    constant: bool


@dataclass(frozen=True, slots=True)
class DownsideEstimate:
    probabilities: NDArray[np.float64]
    receipt: DownsideReceipt


def _sample(labels: NDArray[np.int8], dates: NDArray[np.int32]) -> _Sample:
    if labels.dtype != np.int8 or labels.shape != dates.shape or np.any((labels < -1) | (labels > 1)):
        raise StudyAlgorithmUnavailableError("downside_labels_invalid")
    known = labels >= 0
    days = len(np.unique(dates))
    if not days or len(np.unique(dates[known])) != days:
        raise StudyAlgorithmUnavailableError("downside_date_uncovered")
    return _Sample(len(labels), int(known.sum()), int(np.count_nonzero(labels == 1)), days)


def _known_rows(part: StudyMatrix, sample: _Sample) -> StudyMatrix:
    if sample.known == sample.rows:
        return part
    keep = part.labels >= 0
    return StudyMatrix(
        part.features[keep], part.labels[keep], part.returns_pct[keep],
        part.dates[keep], part.industries[keep], part.regimes[keep], part.factor_names,
    )


def FitDownside(
    fitting: StudyMatrix,
    early: StudyMatrix,
    prediction: StudyMatrix,
    calibration_labels: NDArray[np.int8],
    check: Callable[[], None], *, settings: StudyFittingSettings,
) -> DownsideEstimate:
    """Fit a separate classifier and calibrate only against observed downside labels."""
    check()
    boundary = calibration_labels.size
    if (
        not 0 < boundary < len(prediction.labels)
        or np.any(prediction.labels != -1) or not np.isnan(prediction.returns_pct).all()
    ):
        raise StudyAlgorithmUnavailableError("downside_blind_prediction_invalid")
    calibration = _sample(calibration_labels, prediction.dates[:boundary])
    if (
        calibration.dates != StudyCalibrationDays("production", settings.research)
        or int(prediction.dates[boundary]) - int(prediction.dates[boundary - 1]) <= settings.research.tomorrow_embargo_sessions
    ):
        raise StudyAlgorithmUnavailableError("downside_calibration_dates_invalid")
    train = _sample(fitting.labels, fitting.dates)
    stop = _sample(early.labels, early.dates)
    if (
        int(early.dates[0]) - int(fitting.dates[-1]) <= settings.research.tomorrow_embargo_sessions
        or int(prediction.dates[0]) - int(early.dates[-1]) <= settings.research.tomorrow_embargo_sessions
    ):
        raise StudyAlgorithmUnavailableError("downside_fitting_dates_invalid")
    check()
    raw = FitStudyScores(
        "v2", Strategy.TOMORROW, "lightgbm", _known_rows(fitting, train), _known_rows(early, stop),
        prediction, settings=settings, check=check,
    )
    if raw.shape != prediction.labels.shape or raw.dtype != np.float64 or not np.isfinite(raw).all():
        raise StudyAlgorithmUnavailableError("downside_scores_invalid")
    known = calibration_labels >= 0
    calibrated = CalibrateStudyScores(
        "production", raw[:boundary][known], calibration_labels[known], raw[boundary:], check, settings.research,
    )
    values = calibrated.probabilities
    evaluation_rows = len(raw) - boundary
    if (
        calibrated.rows != calibration.known or values.shape != (evaluation_rows,) or values.dtype != np.float64
        or not np.isfinite(values).all() or np.any((values < 0) | (values > 1))
    ):
        raise StudyAlgorithmUnavailableError("downside_probabilities_invalid")
    values.flags.writeable = False
    return DownsideEstimate(values, DownsideReceipt(
        train, stop, calibration, evaluation_rows, len(values),
        calibrated.method, calibrated.raw_slope, calibrated.slope, calibrated.constant,
    ))


__all__ = ["DownsideEstimate", "DownsideLabel", "DownsideReceipt", "FitDownside"]
