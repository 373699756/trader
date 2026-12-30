"""Reports for independently fitted next-close probability models."""

from dataclasses import dataclass
from datetime import date, datetime
from math import isfinite
from typing import Literal

from trader.recommendation.domain.outcomes.prediction_target import PredictionTarget
from trader.recommendation.domain.scoring.profile_identity import ScoringProfileId
from trader.training.domain.probability_calibration import ProbabilityCalibration
from trader.training.domain.tcn_checkpoints import MAX_TCN_EPOCHS, TcnCheckpointEpochs


def _valid_errors(downside_brier: float, neutral_brier: float, brier: float, log_loss: float) -> bool:
    return (
        all(type(item) in (float, int) and 0 <= item <= 1 for item in (downside_brier, neutral_brier, brier))
        and type(log_loss) in (float, int) and isfinite(log_loss) and log_loss >= 0
    )


@dataclass(frozen=True, slots=True)
class TomorrowEpochAssessment:
    """V5 daily-close proxy, measured on the same dates for each saved epoch."""

    epoch: int
    downside_brier: float
    neutral_brier: float
    brier: float
    log_loss: float
    hits: int
    seats: int
    unsettled: int
    mean_return: float | None

    def __post_init__(self) -> None:
        if (
            type(self.epoch) is not int or not 1 <= self.epoch <= MAX_TCN_EPOCHS
            or not _valid_errors(self.downside_brier, self.neutral_brier, self.brier, self.log_loss)
            or any(type(count) is not int for count in (self.hits, self.seats, self.unsettled))
            or min(self.hits, self.unsettled) < 0 or self.hits + self.unsettled > self.seats
            or (self.mean_return is None) != (self.seats == self.unsettled)
            or (self.mean_return is not None and (
                type(self.mean_return) not in (float, int) or not isfinite(self.mean_return) or self.mean_return < -1
            ))
        ):
            raise ValueError("tomorrow_epoch_assessment_invalid")


@dataclass(frozen=True, slots=True)
class TomorrowDiagnosticAssessment:
    model_identity: str
    fitting_dates: tuple[date, ...]
    early_stopping_dates: tuple[date, ...]
    calibration_dates: tuple[date, ...]
    assessment_dates: tuple[date, ...]
    rows: int
    positive_rows: int
    brier: float
    hits: int | None
    seats: int | None
    unsettled: int | None
    calibration_evidence: ProbabilityCalibration
    baseline_brier: float
    downside_brier: float
    neutral_brier: float
    log_loss: float
    checkpoints: tuple[TomorrowEpochAssessment, ...] = ()

    def __post_init__(self) -> None:
        days = self.fitting_dates + self.early_stopping_dates + self.calibration_dates + self.assessment_dates
        if (
            len(self.model_identity) != 64 or any(c not in "0123456789abcdef" for c in self.model_identity)
            or not self.fitting_dates or not self.calibration_dates or not self.assessment_dates
            or days != tuple(sorted(set(days)))
            or type(self.rows) is not int or type(self.positive_rows) is not int
            or self.rows < 1 or not 0 <= self.positive_rows <= self.rows or not isfinite(self.brier) or not 0 <= self.brier <= 1
            or not 0 <= self.baseline_brier <= 1
            or not _valid_errors(self.downside_brier, self.neutral_brier, self.brier, self.log_loss)
            or self.calibration_evidence.downside is None
        ):
            raise ValueError("tomorrow_diagnostic_assessment_invalid")
        if any(value is not None for value in (self.hits, self.seats, self.unsettled)) and (
            type(self.hits) is not int or type(self.seats) is not int or type(self.unsettled) is not int
            or min(self.hits, self.unsettled) < 0 or self.hits + self.unsettled > self.seats
        ):
            raise ValueError("tomorrow_diagnostic_assessment_invalid")
        if self.checkpoints:
            last = self.checkpoints[-1]
            if (
                tuple(item.epoch for item in self.checkpoints) != TcnCheckpointEpochs(last.epoch)
                or (last.downside_brier, last.neutral_brier, last.brier, last.log_loss)
                != (self.downside_brier, self.neutral_brier, self.brier, self.log_loss)
                or (last.hits, last.seats, last.unsettled) != (self.hits, self.seats, self.unsettled)
                or any(item.seats != self.seats for item in self.checkpoints)
            ):
                raise ValueError("tomorrow_epoch_assessment_invalid")


TomorrowWindow = Literal["source_calendar", "fitting", "early_stopping", "calibration", "assessment"]


@dataclass(frozen=True, slots=True)
class TomorrowWindowShortfall:
    partition: TomorrowWindow
    required_days: int
    available_days: int


@dataclass(frozen=True, slots=True)
class TomorrowProbabilityTrainingResult:
    history_snapshot_hash: str
    model_identity: str | None
    algorithm: str | None
    pending_labels: int = 0
    missing_features: int = 0
    failure: str | None = None
    diagnostic: TomorrowDiagnosticAssessment | None = None
    fitting_dates: tuple[date, ...] = ()
    early_stopping_dates: tuple[date, ...] = ()
    calibration_dates: tuple[date, ...] = ()
    window_shortfall: TomorrowWindowShortfall | None = None
    reused: bool = False
    calibration_evidence: ProbabilityCalibration | None = None
    source_cutoff: date | None = None
    trained_at: datetime | None = None

    @property
    def ready(self) -> bool:
        return self.model_identity is not None and self.failure is None

    @property
    def assessment_rows(self) -> int:
        return self.diagnostic.rows if self.diagnostic is not None else 0

    @property
    def assessment_positive_rows(self) -> int:
        return self.diagnostic.positive_rows if self.diagnostic is not None else 0

    @property
    def assessment_brier(self) -> float | None:
        return self.diagnostic.brier if self.diagnostic is not None else None

    @property
    def assessment_hits(self) -> int | None:
        return self.diagnostic.hits if self.diagnostic is not None else None

    @property
    def assessment_seats(self) -> int | None:
        return self.diagnostic.seats if self.diagnostic is not None else None

    @property
    def assessment_unsettled(self) -> int | None:
        return self.diagnostic.unsettled if self.diagnostic is not None else None


@dataclass(frozen=True, slots=True)
class TomorrowProbabilityProfileResult:
    target: PredictionTarget
    profile: ScoringProfileId
    result: TomorrowProbabilityTrainingResult
