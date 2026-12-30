"""V1 daily return regressions with a separate binary hit model."""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import replace
from typing import TYPE_CHECKING

import numpy as np

from trader.training.domain.evaluation.return_study import ReturnCandidate
from trader.training.domain.evaluation.study_local import LOCAL_FACTORS
from trader.training.infra.research.study_algorithms import (
    Check,
    Scores,
    StudyAlgorithmUnavailableError,
    StudyLogisticScores,
    StudyReturnRows,
)
from trader.training.infra.research.study_fit import StudyFoldInputs
from trader.training.infra.research.study_scoring import StudyFittingSettings

if TYPE_CHECKING:
    from trader.training.infra.research.return_models import ReturnResult, ReturnScores


def _predict(
    design: Scores,
    centered: Scores,
    evaluation: Scores,
    intercept: float,
    penalty: float,
) -> Scores:
    # Centering leaves the intercept outside the augmented least-squares penalty.
    if penalty:
        width = design.shape[1]
        design = np.vstack((design, np.sqrt(penalty) * np.eye(width)))
        centered = np.concatenate((centered, np.zeros(width)))
    try:
        weights = np.linalg.lstsq(design, centered, rcond=None)[0]
    except np.linalg.LinAlgError as exc:
        raise StudyAlgorithmUnavailableError("return_linear_fit_failed") from exc
    values = np.asarray(evaluation @ weights + intercept, dtype=np.float64)
    if not np.isfinite(values).all():
        raise StudyAlgorithmUnavailableError("return_linear_predictions_invalid")
    return values


def LinearModels(
    candidate: ReturnCandidate,
    inputs: StudyFoldInputs,
    settings: StudyFittingSettings,
    check: Check,
    result: ReturnResult,
) -> Iterator[ReturnScores]:
    """Share calibrated hit probabilities across OLS and Ridge on the same settled returns."""
    fitting, prediction = inputs.fitting, inputs.prediction
    if (
        candidate.profile != "v1"
        or candidate.factors != LOCAL_FACTORS
        or fitting.factor_names != candidate.factors
        or fitting.features.shape[1] != candidate.width
    ):
        raise StudyAlgorithmUnavailableError("return_linear_inputs_invalid")
    check()
    settled = StudyReturnRows(fitting)
    if len(settled.labels) < settings.v1.minimum_training_rows:
        raise StudyAlgorithmUnavailableError("return_linear_training_rows_insufficient")

    # Confirmed suspended misses still carry a binary label, but no continuous target.
    logits = StudyLogisticScores(
        "logistic",
        fitting,
        prediction.features,
        prediction.dates,
        check,
        None,
        settings.v1.l2_penalty,
    )
    check()
    mean = settled.features.mean(axis=0, dtype=np.float64)
    scale = settled.features.std(axis=0, dtype=np.float64)
    scale[scale == 0] = 1
    design = (settled.features - mean) / scale
    evaluation = (prediction.features[len(inputs.calibration_labels):] - mean) / scale
    returns = settled.returns_pct.astype(np.float64, copy=False)
    intercept = float(returns.mean())
    centered = returns - intercept

    check()
    ordinary = _predict(
        design,
        centered,
        evaluation,
        intercept,
        penalty=0.0,
    )
    linear = result("linear", logits, ordinary)
    yield linear
    check()
    ridge = _predict(
        design,
        centered,
        evaluation,
        intercept,
        penalty=settings.research.ridge_penalty,
    )
    yield replace(linear, model="ridge", order_values=ridge)
