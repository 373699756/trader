"""Fit monotone binary probability calibration and encode its observed provenance."""

from collections.abc import Callable
from math import isfinite, log
from typing import get_args

import numpy as np

from trader.training.domain.probability_calibration import CalibrationMethod, ProbabilityCalibration
from trader.training.infra.logistic_fitting import FitBinaryLogistic


def _mean_probability(scores: np.ndarray, intercept: float, slope: float) -> float:
    logits = intercept + slope * scores
    if not np.isfinite(logits).all():
        raise ValueError("probability_calibration_logits_invalid")
    return float(np.mean(np.exp(-np.logaddexp(0.0, -logits))))


def FitProbabilityCalibration(
    scores: np.ndarray, labels: np.ndarray, check: Callable[[], None],
) -> ProbabilityCalibration:
    check()
    if (
        scores.ndim != 1 or labels.shape != scores.shape or not len(labels)
        or not np.isfinite(scores).all() or not np.isin(labels, (0, 1)).all()
    ):
        raise ValueError("probability_calibration_inputs_invalid")
    positives = int(np.count_nonzero(labels))
    if not 0 < positives < len(labels):
        raise ValueError("probability_partition_requires_both_labels")
    intercept, slopes = FitBinaryLogistic(scores[:, None], labels, 0.001, check)
    original = float(slopes[0])
    minimum, maximum = float(np.min(scores)), float(np.max(scores))
    if isfinite(original) and original > 0:
        return ProbabilityCalibration(
            "fitted", original, intercept, original, len(labels), positives,
            _mean_probability(scores, intercept, original), minimum == maximum,
        )

    method: CalibrationMethod
    if not isfinite(original):
        method = "fixed_nonfinite"
    elif original == 0:
        method = "fixed_zero"
    else:
        method = "fixed_negative"
    rate = positives / len(labels)
    base = log(rate / (1 - rate))
    lower, upper = base - maximum, base - minimum
    for _ in range(64):
        check()
        intercept = lower / 2 + upper / 2
        predicted = _mean_probability(scores, intercept, 1.0)
        if abs(predicted - rate) <= 1e-12:
            return ProbabilityCalibration(
                method, original if isfinite(original) else None, intercept, 1.0, len(labels), positives,
                predicted, minimum == maximum,
            )
        if predicted < rate:
            lower = intercept
        else:
            upper = intercept
    raise ValueError("probability_calibration_intercept_not_converged")


def EncodeProbabilityCalibration(result: ProbabilityCalibration) -> dict[str, object]:
    return {
        "method": result.method, "raw_slope": result.raw_slope, "intercept": result.intercept, "slope": result.slope,
        "rows": result.rows, "positive_rows": result.positive_rows, "mean_probability": result.mean_probability,
        "constant_scores": result.constant_scores,
    }


def DecodeProbabilityCalibration(value: object) -> ProbabilityCalibration:
    if not isinstance(value, dict) or set(value) != {
        "method", "raw_slope", "intercept", "slope", "rows", "positive_rows", "mean_probability", "constant_scores",
    }:
        raise ValueError("probability_calibration_evidence_invalid")
    if (
        value["method"] not in get_args(CalibrationMethod)
        or any(type(value[key]) not in {int, float} for key in ("intercept", "slope", "mean_probability"))
        or (value["raw_slope"] is not None and type(value["raw_slope"]) not in {int, float})
    ):
        raise ValueError("probability_calibration_evidence_invalid")
    try:
        return ProbabilityCalibration(
            value["method"], None if value["raw_slope"] is None else float(value["raw_slope"]),
            float(value["intercept"]), float(value["slope"]), value["rows"], value["positive_rows"],
            float(value["mean_probability"]), value["constant_scores"],
        )
    except OverflowError as exc:
        raise ValueError("probability_calibration_evidence_invalid") from exc


__all__ = ["DecodeProbabilityCalibration", "EncodeProbabilityCalibration", "FitProbabilityCalibration"]
