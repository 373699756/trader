"""Calibration of the D25 hit probability from the observed label partitions."""

import logging
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import date

import numpy as np

from trader.recommendation.domain.publication.models import Strategy
from trader.recommendation.domain.scoring.profile_identity import ScoringProfileId
from trader.training.application.training_progress import TrainingProgress
from trader.training.domain.d25_assessment import D25ProbabilityAssessment
from trader.training.domain.probability_calibration import ProbabilityCalibration
from trader.training.infra.probability_calibration import (
    CalibratedOutcomes,
    ClassMetrics,
    FitOutcomeCalibration,
    FitProbabilityCalibration,
)


class D25ProbabilityCalibrationError(ValueError):
    """The fitted probability model failed its independent calibration gate."""


@contextmanager
def ReportD25Calibration(progress: Callable[[TrainingProgress], None] | None) -> Iterator[None]:
    if progress is None:
        yield
        return
    progress(TrainingProgress("model_calibration", "started", 0, 1, strategy=Strategy.D25))
    try:
        yield
    except ValueError:
        progress(TrainingProgress("model_calibration", "failed", 0, 1, strategy=Strategy.D25))
        raise
    progress(TrainingProgress("model_calibration", "completed", 1, 1, strategy=Strategy.D25))


def HasD25ProbabilityLabels(labels: np.ndarray) -> bool:
    return bool(np.array_equal(np.unique(labels), (0, 1, 2)))


def CalibrateD25Outcomes(
    scores: np.ndarray, labels: np.ndarray, check: Callable[[], None],
) -> ProbabilityCalibration:
    if not HasD25ProbabilityLabels(labels):
        raise D25ProbabilityCalibrationError("d25_probability_calibration_labels_insufficient")
    return FitOutcomeCalibration(scores, labels, check)


def CalibrateD25Probability(
    profile: ScoringProfileId, scores: np.ndarray, labels: np.ndarray, check: Callable[[], None],
) -> ProbabilityCalibration:
    """Calibrate the separate binary event studies that have no observed loss labels."""
    if not np.array_equal(np.unique(labels), (0, 1)):
        raise D25ProbabilityCalibrationError("d25_probability_calibration_labels_insufficient")
    calibration = FitProbabilityCalibration(scores, labels, check)
    if calibration.method != "fitted":
        logging.getLogger(__name__).warning(
            "D25 %s 达标概率固定斜率为 1；原始斜率 %s，校准 %d 行，达标 %d 行，平均预测概率 %.6f",
            profile.upper(), calibration.raw_slope if calibration.raw_slope is not None else "非有限值",
            calibration.rows, calibration.positive_rows, calibration.mean_probability,
        )
    return calibration


def CalibratedD25Probabilities(
    scores: np.ndarray, calibration: tuple[float, float], *, allow_missing: bool = False,
) -> np.ndarray:
    intercept, slope = calibration
    with np.errstate(over="ignore", invalid="ignore"):
        logits = intercept + slope * scores
        valid = np.isfinite(logits)
        if not valid.all():
            if not allow_missing:
                raise ValueError("d25_probability_prediction_nonfinite")
            # An infinite logit must not turn into a valid probability of zero or one.
            logits = np.where(valid, logits, np.nan)
        return np.exp(-np.logaddexp(0.0, -logits))


def AssessD25Probabilities(
    scores: np.ndarray, labels: np.ndarray, calibration: ProbabilityCalibration, *,
    validation_dates: tuple[date, ...], scored_dates: set[date], sample_rows: int, labeled_rows: int,
    training_rows: int, training_positive_rows: int,
) -> D25ProbabilityAssessment:
    if scores.ndim not in (1, 2) or labels.shape != (len(scores),) or not np.isin(labels, (0, 1, 2)).all():
        raise ValueError("d25_probability_assessment_inputs_invalid")
    probabilities = CalibratedOutcomes(scores, calibration)
    hits = labels == 2
    downside = neutral = brier = loss = None
    if len(labels):
        downside, neutral, brier, loss = ClassMetrics(probabilities, labels)
    prevalence = training_positive_rows / training_rows
    return D25ProbabilityAssessment(
        validation_dates, tuple(sorted(scored_dates)), sample_rows, labeled_rows, len(labels), int(hits.sum()),
        training_rows, training_positive_rows, brier,
        float(np.mean(np.square(prevalence - hits))) if len(labels) else None,
        downside, neutral, loss,
    )
