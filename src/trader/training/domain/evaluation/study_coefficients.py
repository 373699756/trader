"""Coefficient direction across independent study folds, never per-security output."""

from dataclasses import dataclass
from math import isfinite
from statistics import fmean, pstdev


@dataclass(frozen=True, slots=True)
class StudyCoefficients:
    regime: int | None
    weights: tuple[float, ...]

    def __post_init__(self) -> None:
        if (
            self.regime is not None and (type(self.regime) is not int or self.regime not in (-1, 0, 1))
            or not self.weights or any(type(value) is not float or not isfinite(value) for value in self.weights)
        ):
            raise ValueError("study_coefficients_invalid")


@dataclass(frozen=True, slots=True)
class CoefficientStability:
    regime: int | None
    feature_index: int
    folds: int
    missing_folds: int
    mean: float
    standard_deviation: float | None
    positive_count: int
    negative_count: int
    zero_count: int
    sign_stable: bool | None


def SummarizeStudyCoefficients(folds: tuple[tuple[StudyCoefficients, ...], ...]) -> tuple[CoefficientStability, ...]:
    """A single fold or missing expert cannot establish direction across the declared evaluations."""
    widths = {len(item.weights) for fold in folds for item in fold}
    regimes = tuple(dict.fromkeys(item.regime for fold in folds for item in fold))
    if (
        len(widths) > 1 or (None in regimes and len(regimes) != 1)
        or any(len(fold) != len({item.regime for item in fold}) for fold in folds)
    ):
        raise ValueError("study_coefficient_folds_inconsistent")
    summaries = []
    for regime in regimes:
        rows = tuple(item.weights for fold in folds for item in fold if item.regime == regime)
        count = len(rows)
        for index, values in enumerate(zip(*rows, strict=True)):
            positive = sum(value > 0 for value in values)
            negative = sum(value < 0 for value in values)
            summaries.append(CoefficientStability(
                regime, index, count, len(folds) - count, fmean(values), pstdev(values) if count > 1 else None,
                positive, negative, count - positive - negative,
                max(positive, negative) == count if count == len(folds) and count > 1 else None,
            ))
    return tuple(summaries)
