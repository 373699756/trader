"""Immutable fit receipts. Per-stock scores exist only until the paired comparison completes."""

from dataclasses import dataclass

from trader.training.domain.evaluation.study_coefficients import StudyCoefficients
from trader.training.domain.evaluation.study_local import LocalWeights
from trader.training.domain.evaluation.study_selection import StudyForecast


@dataclass(frozen=True, slots=True)
class StudyInputCoverage:
    retained: int
    complete: int
    missing_industry: int
    local_scores: int | None
    missing_target: int


@dataclass(frozen=True, slots=True)
class StudyTimings:
    history_seconds: float
    feature_seconds: float
    scoring_seconds: float
    calibration_seconds: float
    cpu_seconds: float


@dataclass(frozen=True, slots=True)
class CalibrationReceipt:
    method: str
    raw_slope: float | None
    slope: float | None
    constant: bool
    rows: int
    training_rows: int
    early_rows: int
    training_prevalence: float
    coefficients: tuple[StudyCoefficients, ...] = ()
    rolling_local_weights: LocalWeights | None = None
    timings: StudyTimings | None = None


@dataclass(frozen=True, slots=True)
class StudyRun:
    forecasts: tuple[StudyForecast, ...]
    receipts: tuple[CalibrationReceipt, ...]
    unavailable: str | None = None
