"""Fit monotone binary probability calibration and encode its observed provenance."""

from collections.abc import Callable
from dataclasses import replace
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


def _contrasts(scores: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
    """Return hit vs rest and downside vs neutral log odds, or opposite rank directions."""
    if scores.ndim == 1:
        return scores, -scores
    if scores.ndim != 2 or scores.shape[1] != 3:
        raise ValueError("outcome_score_shape_invalid")
    return scores[:, 2] - np.logaddexp(scores[:, 0], scores[:, 1]), scores[:, 0] - scores[:, 1]


def FitOutcomeCalibration(
    scores: np.ndarray, labels: np.ndarray, check: Callable[[], None],
) -> ProbabilityCalibration:
    """Use an independent calibration split. The second event is conditional on a miss."""
    hit_score, downside_score = _contrasts(scores)
    if (
        labels.shape != hit_score.shape or not np.isfinite(scores).all()
        or not np.array_equal(np.unique(labels), [0, 1, 2])
    ):
        raise ValueError("outcome_calibration_requires_three_classes")
    misses = labels != 2
    hit = FitProbabilityCalibration(hit_score, (labels == 2).astype(float), check)
    loss = FitProbabilityCalibration(downside_score[misses], (labels[misses] == 0).astype(float), check)
    return replace(hit, downside=loss)


def CalibratedOutcomes(
    scores: np.ndarray, calibration: ProbabilityCalibration, *, allow_missing: bool = False,
) -> np.ndarray:
    """The two contrasts reconstruct a softmax exactly for identity calibrations."""
    loss = calibration.downside
    if loss is None:
        raise ValueError("downside_calibration_required")
    hit_score, downside_score = _contrasts(scores)
    valid = np.isfinite(hit_score) & np.isfinite(downside_score)
    if not allow_missing and not valid.all():
        raise ValueError("outcome_score_nonfinite")
    hit_logit = calibration.intercept + calibration.slope * hit_score[valid]
    downside_logit = loss.intercept + loss.slope * downside_score[valid]
    if not np.isfinite(hit_logit).all() or not np.isfinite(downside_logit).all():
        raise ValueError("outcome_calibration_nonfinite")
    result = np.full((len(hit_score), 3), np.nan)
    miss = np.exp(-np.logaddexp(0., hit_logit))
    result[valid, 0] = miss * np.exp(-np.logaddexp(0., -downside_logit))
    result[valid, 1] = miss * np.exp(-np.logaddexp(0., downside_logit))
    result[valid, 2] = np.exp(-np.logaddexp(0., -hit_logit))
    return result


def ClassMetrics(probabilities: np.ndarray, labels: np.ndarray) -> tuple[float, float, float, float]:
    if (
        not len(labels) or labels.ndim != 1 or probabilities.shape != (len(labels), 3)
        or not np.isin(labels, (0, 1, 2)).all() or not np.isfinite(probabilities).all()
        or (probabilities < 0).any() or (probabilities > 1).any()
        or not np.allclose(probabilities.sum(axis=1), 1., rtol=0., atol=1e-10)
    ):
        raise ValueError("outcome_metrics_invalid")
    observed = labels[:, None] == np.arange(3)
    brier = np.mean((probabilities - observed)**2, axis=0)
    loss = -np.mean(np.log(np.maximum(probabilities[observed], np.finfo(float).tiny)))
    return float(brier[0]), float(brier[1]), float(brier[2]), float(loss)


def EncodeProbabilityCalibration(result: ProbabilityCalibration) -> dict[str, object]:
    return {
        "method": result.method, "raw_slope": result.raw_slope, "intercept": result.intercept, "slope": result.slope,
        "rows": result.rows, "positive_rows": result.positive_rows, "mean_probability": result.mean_probability,
        "constant_scores": result.constant_scores,
        **({} if result.downside is None else {"downside": EncodeProbabilityCalibration(result.downside)}),
    }


def DecodeProbabilityCalibration(value: object) -> ProbabilityCalibration:
    downside = None
    if isinstance(value, dict) and "downside" in value:
        value = value.copy()
        conditional = value.pop("downside")
        if not isinstance(conditional, dict) or "downside" in conditional:
            raise ValueError("conditional_loss_calibration_invalid")
        downside = DecodeProbabilityCalibration(conditional)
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
            float(value["mean_probability"]), value["constant_scores"], downside,
        )
    except OverflowError as exc:
        raise ValueError("probability_calibration_evidence_invalid") from exc


__all__ = [
    "CalibratedOutcomes", "ClassMetrics", "DecodeProbabilityCalibration", "EncodeProbabilityCalibration",
    "FitOutcomeCalibration", "FitProbabilityCalibration",
]
