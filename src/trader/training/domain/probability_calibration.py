"""Target calibration and, for joint forecasts, loss conditional on missing the target."""

from __future__ import annotations

from dataclasses import dataclass
from math import isfinite
from typing import Literal

CalibrationMethod = Literal["fitted", "fixed_negative", "fixed_zero", "fixed_nonfinite"]


@dataclass(frozen=True, slots=True)
class ProbabilityCalibration:
    method: CalibrationMethod
    raw_slope: float | None
    intercept: float
    slope: float
    rows: int
    positive_rows: int
    mean_probability: float
    constant_scores: bool
    downside: ProbabilityCalibration | None = None

    def __post_init__(self) -> None:
        if (
            self.downside is not None and (
                self.downside.downside is not None or self.downside.rows != self.rows - self.positive_rows
            )
        ):
            raise ValueError("conditional_loss_calibration_rows_invalid")
        if (
            not isfinite(self.intercept) or not isfinite(self.slope) or self.slope <= 0
            or (self.raw_slope is not None and not isfinite(self.raw_slope))
            or not 0 <= self.mean_probability <= 1
            or type(self.rows) is not int or type(self.positive_rows) is not int
            or not 0 < self.positive_rows < self.rows or type(self.constant_scores) is not bool
        ):
            raise ValueError("probability_calibration_evidence_invalid")
        if self.raw_slope is None:
            expected = "fixed_nonfinite"
        elif self.raw_slope == 0:
            expected = "fixed_zero"
        elif self.raw_slope < 0:
            expected = "fixed_negative"
        else:
            expected = "fitted"
        if self.method != expected or (
            self.slope != self.raw_slope if expected == "fitted" else
            self.slope != 1.0 or abs(self.mean_probability - self.positive_rows / self.rows) > 1e-12
        ):
            raise ValueError("probability_calibration_evidence_invalid")

    @property
    def weights(self) -> tuple[float, float]:
        return self.intercept, self.slope


__all__ = ["CalibrationMethod", "ProbabilityCalibration"]
