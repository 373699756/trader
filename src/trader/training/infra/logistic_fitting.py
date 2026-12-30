"""Numerically stable L2 softmax fitting and binary probability calibration."""

import math
from collections.abc import Callable

import numpy as np
from numpy.typing import NDArray

_FloatArray = NDArray[np.float64]


def FitMulticlassLogistic(
    features: _FloatArray, labels: _FloatArray, ridge: float, check: Callable[[], None],
) -> tuple[_FloatArray, _FloatArray]:
    """Fit centered multinomial coefficients using two independent logit contrasts."""
    if (
        features.ndim != 2 or labels.shape != (len(features),) or not np.isfinite(features).all()
        or not np.array_equal(np.unique(labels), [0, 1, 2]) or not math.isfinite(ridge) or ridge < 0
    ):
        raise ValueError("multinomial_inputs_invalid")
    # The neutral class is the reference. Center the L2 penalty to treat classes symmetrically.
    width = features.shape[1] + 1
    penalty = np.kron(np.array([[2., -1.], [-1., 2.]]) / 3, np.diag([0.] + [ridge] * (width - 1)))
    counts = np.bincount(labels.astype(np.intp))
    weights = np.zeros((2, width))
    weights[:, 0] = np.log(counts[[0, 2]] / counts[1])

    def evaluate(coefficients: _FloatArray, derivatives: bool) -> tuple[float, _FloatArray, _FloatArray]:
        flat = coefficients.reshape(-1)
        gradient = penalty @ flat
        hessian = penalty.copy()
        loss = float(flat @ gradient) / 2
        for start in range(0, len(labels), 32768):
            check()
            rows = slice(start, start + 32768)
            x = features[rows]
            design = np.empty((len(x), width))
            design[:, 0] = 1.
            design[:, 1:] = x
            logits = design @ coefficients.T
            log_z = np.logaddexp(0., np.logaddexp(logits[:, 0], logits[:, 1]))
            observed = labels[rows, None] == np.array([0, 2])
            loss += float(np.sum(log_z) - logits[observed].sum())
            if derivatives:
                p = np.exp(logits - log_z[:, None])
                gradient += ((p - observed).T @ design).reshape(-1)
                for i in range(2):
                    for j in range(i + 1):
                        variance = p[:, i] * ((i == j) - p[:, j])
                        block = design.T @ (design * variance[:, None])
                        left, right = slice(i * width, (i + 1) * width), slice(j * width, (j + 1) * width)
                        hessian[left, right] += block
                        if i != j:
                            hessian[right, left] += block.T
        return loss, gradient, hessian

    for _iteration in range(30):
        loss, gradient, hessian = evaluate(weights, True)
        try:
            step = np.linalg.solve(hessian, gradient).reshape(weights.shape)
        except np.linalg.LinAlgError as exc:
            raise ValueError("multinomial_singular_fit") from exc
        if np.max(np.abs(step)) < 1e-7:
            break
        for exponent in range(12):
            proposal = weights - step / (2**exponent)
            updated = evaluate(proposal, False)[0]
            if updated <= loss + abs(loss) * 1e-12:
                weights = proposal
                break
        else:
            raise ValueError("multinomial_step_unstable")
    centered = np.column_stack((weights[0], np.zeros(width), weights[1]))
    centered -= centered.mean(axis=1, keepdims=True)
    return centered[0], centered[1:]


def FitBinaryLogistic(
    features: _FloatArray, labels: _FloatArray, ridge: float, check: Callable[[], None],
) -> tuple[float, _FloatArray]:
    if not (np.any(labels == 1) and np.any(labels == 0)):
        raise ValueError("probability_partition_requires_both_labels")
    params: _FloatArray = np.zeros(features.shape[1] + 1, dtype=np.float64)
    positive = float(labels.mean())
    params[0] = math.log(positive / (1 - positive))
    design: _FloatArray = np.empty((len(labels), len(params)), dtype=np.float64)
    design[:, 0] = 1
    design[:, 1:] = features
    penalty = np.eye(len(params)) * ridge
    penalty[0, 0] = 1e-8

    def loss(parameters: _FloatArray) -> float:
        scores = design @ parameters
        return float(np.sum(np.logaddexp(0, scores) - labels * scores) + parameters @ penalty @ parameters / 2)

    for _iteration in range(30):
        check()
        fitted = np.exp(-np.logaddexp(0.0, -(design @ params)))
        variance = fitted * (1 - fitted)
        hessian = design.T @ (design * variance[:, None]) + penalty
        gradient = design.T @ (fitted - labels) + penalty @ params
        step = np.linalg.solve(hessian, gradient)
        if np.max(np.abs(step)) < 1e-7:
            break
        baseline = loss(params)
        tolerance = 1e-12 * max(1.0, abs(baseline))
        for exponent in range(12):
            proposal = params - step / (2 ** exponent)
            improvement = baseline - loss(proposal)
            if improvement > tolerance:
                params = proposal
                break
            if abs(improvement) <= tolerance:
                return float(params[0]), params[1:]
        else:
            raise ValueError("probability_logistic_step_unstable")
    return float(params[0]), params[1:]
