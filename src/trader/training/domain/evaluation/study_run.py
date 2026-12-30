"""Immutable fit receipts. Per-stock scores exist only until the paired comparison completes."""

from dataclasses import dataclass
from datetime import date

from trader.training.domain.evaluation.study_coefficients import StudyCoefficients
from trader.training.domain.evaluation.study_local import LocalWeights
from trader.training.domain.evaluation.study_selection import StudyForecast


@dataclass(frozen=True, slots=True)
class StudyHistoryWindowAudit:
    """One D25 control day, comparing the same rows before and after a stricter history gate."""

    trade_date: date
    required_prior: int
    common_rows: int
    removed_short_listing: int
    removed_gaps: int
    removed_hits: int
    removed_pending: int
    residual_changed: int
    market_changed: int | None
    max_residual_delta: float | None
    max_market_delta: float | None
    membership_hash: str


@dataclass(frozen=True, slots=True)
class StudyInputCoverage:
    retained: int
    complete: int
    missing_industry: int
    local_scores: int | None
    missing_target: int
    resumed: int = 0
    resumed_after_inferred: int = 0
    valuation_restored: int = 0
    short_listing: int = 0
    completed_history: StudyHistoryWindowAudit | None = None


@dataclass(frozen=True, slots=True)
class StudyIndustryFit:
    """Labeled fitting rows in one industry, including industries denied a model."""

    industry: str
    rows: int
    positive_rows: int
    dates: int
    reason: str | None

    @property
    def fitted(self) -> bool:
        return self.reason is None


@dataclass(frozen=True, slots=True)
class StudyIndustryFailure:
    """All industry models were denied in this one-based fold. No calibration was performed."""

    fold: int
    industry_fits: tuple[StudyIndustryFit, ...]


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
    industry_fits: tuple[StudyIndustryFit, ...] = ()
    training_dates: int = 0


@dataclass(frozen=True, slots=True)
class StudyRun:
    forecasts: tuple[StudyForecast, ...]
    receipts: tuple[CalibrationReceipt, ...]
    unavailable: str | None = None
    industry_failure: StudyIndustryFailure | None = None
