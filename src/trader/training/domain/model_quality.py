"""Validation and calibration evidence for one fitted probability model."""

from dataclasses import dataclass
from datetime import date, datetime
from math import isfinite
from zoneinfo import ZoneInfo

from trader.training.domain.probability_calibration import ProbabilityCalibration

_SHANGHAI = ZoneInfo("Asia/Shanghai")


@dataclass(frozen=True, slots=True)
class ModelQuality:
    trained_at: datetime
    source_cutoff: date
    label_cutoff: date
    calibration: ProbabilityCalibration
    validation_start: date
    validation_end: date
    scored_rows: int
    brier: float | None
    baseline_brier: float | None
    coverage_complete: bool
    diagnostic_calibration: ProbabilityCalibration | None = None
    hits: int | None = None
    seats: int | None = None
    unsettled: int | None = None

    def __post_init__(self) -> None:
        if self.trained_at.utcoffset() is None:
            raise ValueError("invalid_probability_model_quality")
        try:
            training_date = self.trained_at.astimezone(_SHANGHAI).date()
        except OverflowError as exc:
            raise ValueError("invalid_probability_model_quality") from exc
        if (
            training_date < self.source_cutoff
            or self.label_cutoff > self.source_cutoff
            or not self.validation_start <= self.validation_end <= self.source_cutoff
            or type(self.scored_rows) is not int or self.scored_rows < 0
            or type(self.coverage_complete) is not bool
            or (self.coverage_complete and self.scored_rows == 0)
            or any(value is not None and (type(value) not in (int, float) or not isfinite(value) or not 0 <= value <= 1)
                   for value in (self.brier, self.baseline_brier))
        ):
            raise ValueError("invalid_probability_model_quality")
        if any(value is not None for value in (self.hits, self.seats, self.unsettled)) and (
            type(self.hits) is not int or type(self.seats) is not int or type(self.unsettled) is not int
            or min(self.hits, self.unsettled) < 0 or self.hits + self.unsettled > self.seats
        ):
            raise ValueError("invalid_probability_model_seat_counts")
