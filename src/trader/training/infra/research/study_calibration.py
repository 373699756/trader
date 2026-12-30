"""Independent study calibration. Uncovered evaluation rows remain uncovered."""

from collections.abc import Callable
from dataclasses import dataclass

import numpy as np
from numpy.typing import NDArray
from threadpoolctl import threadpool_limits

from trader.training.domain.evaluation.research_plan import ResearchSettings
from trader.training.domain.evaluation.study_schedule import CALIBRATIONS, StudyCalibrationDays
from trader.training.infra.d25.calibration import CalibratedD25Probabilities
from trader.training.infra.probability_calibration import FitProbabilityCalibration
from trader.training.infra.research.study_algorithms import StudyAlgorithmUnavailableError


@dataclass(frozen=True, slots=True)
class StudyCalibration:
    probabilities: NDArray[np.float64]
    method: str
    raw_slope: float | None
    slope: float | None
    constant: bool
    rows: int


def CalibrateStudyScores(
    method: str, scores: NDArray[np.float64], labels: NDArray[np.int8], evaluation: NDArray[np.float64],
    check: Callable[[], None], settings: ResearchSettings,
) -> StudyCalibration:
    """The caller enforces distinct calendar sessions and passes only covered calibration rows."""
    check()
    if method not in CALIBRATIONS:
        raise StudyAlgorithmUnavailableError("study_calibration_method_invalid")
    if (
        scores.ndim != 1 or labels.shape != scores.shape or evaluation.ndim != 1
        or scores.dtype != np.float64 or labels.dtype != np.int8 or evaluation.dtype != np.float64
        or not np.isfinite(scores).all() or not np.isin(labels, (0, 1)).all() or np.isinf(evaluation).any()
    ):
        raise StudyAlgorithmUnavailableError("study_calibration_inputs_invalid")
    if len(labels) < StudyCalibrationDays(method, settings):
        raise StudyAlgorithmUnavailableError("study_calibration_rows_insufficient")
    if not np.any(labels == 0) or not np.any(labels == 1):
        raise StudyAlgorithmUnavailableError("study_calibration_single_class")
    covered = np.isfinite(evaluation)
    if not np.any(covered):
        raise StudyAlgorithmUnavailableError("study_evaluation_uncovered")
    probabilities = np.full(len(evaluation), np.nan, dtype=np.float64)
    if method == "isotonic":
        knots, fitted = _isotonic(scores, labels, check)
        probabilities[covered] = np.interp(evaluation[covered], knots, fitted)
        check()
        return StudyCalibration(probabilities, method, None, None, bool(fitted[0] == fitted[-1]), len(labels))
    try:
        with threadpool_limits(limits=1, user_api="blas"):
            calibration = FitProbabilityCalibration(scores, labels, check)
        probabilities[covered] = CalibratedD25Probabilities(evaluation[covered], calibration.weights)
    except (ValueError, FloatingPointError, np.linalg.LinAlgError) as exc:
        raise StudyAlgorithmUnavailableError("study_calibration_fit_failed") from exc
    check()
    return StudyCalibration(
        probabilities, method, calibration.raw_slope, calibration.slope, calibration.constant_scores, calibration.rows,
    )


def _isotonic(
    scores: NDArray[np.float64], labels: NDArray[np.int8], check: Callable[[], None],
) -> tuple[NDArray[np.float64], NDArray[np.float64]]:
    """Group identical scores, then pool adjacent violations using the number of observations as weight."""
    knots, positions, counts = np.unique(scores, return_inverse=True, return_counts=True)
    hits = np.bincount(positions, weights=labels)
    check()
    ends = np.empty(len(knots), dtype=np.int64)
    blocks = 0
    for index in range(len(knots)):
        if index % 4096 == 0:
            check()
        hits[blocks], counts[blocks] = hits[index], counts[index]
        ends[blocks] = index + 1
        blocks += 1
        while blocks > 1:
            left, right = blocks - 2, blocks - 1
            if hits[left] * counts[right] <= hits[right] * counts[left]:
                break
            hits[left] += hits[right]
            counts[left] += counts[right]
            ends[left] = ends[right]
            blocks -= 1
    sizes = np.diff(ends[:blocks], prepend=0)
    return knots, np.repeat(hits[:blocks] / counts[:blocks], sizes)
