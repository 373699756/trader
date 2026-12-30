"""Engineering evidence for a fixed D25 outcome model on untouched validation dates."""

import math
from dataclasses import dataclass
from datetime import date, datetime

from trader.training.domain.probability_calibration import ProbabilityCalibration
from trader.training.domain.tcn_checkpoints import MAX_TCN_EPOCHS, TcnCheckpointEpochs


@dataclass(frozen=True, slots=True)
class D25Checkpoint:
    """V5 probability and ranking diagnostics on labeled validation samples only."""

    epoch: int
    downside_brier: float
    neutral_brier: float
    brier: float
    log_loss: float
    hits: int
    seats: int

    def __post_init__(self) -> None:
        if (
            type(self.epoch) is not int or not 1 <= self.epoch <= MAX_TCN_EPOCHS
            or type(self.hits) is not int or type(self.seats) is not int or not 0 <= self.hits <= self.seats
            or isinstance(self.log_loss, bool) or not math.isfinite(self.log_loss) or self.log_loss < 0
            or any(isinstance(item, bool) or not 0 <= item <= 1
                   for item in (self.downside_brier, self.neutral_brier, self.brier))
        ):
            raise ValueError("d25_checkpoint_invalid")


@dataclass(frozen=True, slots=True)
class D25ProbabilityAssessment:
    validation_dates: tuple[date, ...]
    scored_dates: tuple[date, ...]
    sample_rows: int
    labeled_rows: int
    scored_rows: int
    positive_rows: int
    training_rows: int
    training_positive_rows: int
    brier: float | None
    baseline_brier: float | None
    downside_brier: float | None = None
    neutral_brier: float | None = None
    log_loss: float | None = None
    checkpoints: tuple[D25Checkpoint, ...] = ()

    def __post_init__(self) -> None:
        if (
            not self.validation_dates or self.validation_dates != tuple(sorted(set(self.validation_dates)))
            or self.scored_dates != tuple(sorted(set(self.scored_dates)))
            or not set(self.scored_dates) <= set(self.validation_dates)
            or not 0 <= self.positive_rows <= self.scored_rows <= self.labeled_rows <= self.sample_rows
            or not 0 < self.training_positive_rows < self.training_rows
            or len(self.scored_dates) > self.scored_rows or bool(self.scored_dates) != bool(self.scored_rows)
            or any(type(n) is not int for n in (
                self.sample_rows, self.labeled_rows, self.scored_rows, self.positive_rows,
                self.training_rows, self.training_positive_rows,
            ))
        ):
            raise ValueError("d25_probability_assessment_counts_invalid")
        for score in (self.brier, self.baseline_brier, self.downside_brier, self.neutral_brier):
            if (score is None) != (self.scored_rows == 0) or (
                score is not None and (isinstance(score, bool) or not math.isfinite(score) or not 0 <= score <= 1)
            ):
                raise ValueError("d25_probability_assessment_metric_invalid")
        if (self.log_loss is None) != (self.scored_rows == 0) or (
            self.log_loss is not None and (
                isinstance(self.log_loss, bool) or not math.isfinite(self.log_loss) or self.log_loss < 0
            )
        ):
            raise ValueError("d25_probability_assessment_metric_invalid")
        if self.checkpoints:
            final = self.checkpoints[-1]
            if (
                tuple(point.epoch for point in self.checkpoints) != TcnCheckpointEpochs(final.epoch)
                or any(not 0 < point.seats <= min(self.scored_rows, len(self.scored_dates) * 6)
                       or point.hits > self.positive_rows for point in self.checkpoints)
                or (final.downside_brier, final.neutral_brier, final.brier, final.log_loss)
                != (self.downside_brier, self.neutral_brier, self.brier, self.log_loss)
            ):
                raise ValueError("d25_checkpoint_assessment_invalid")
        if self.baseline_brier is not None:
            prevalence = self.training_positive_rows / self.training_rows
            positives = self.positive_rows / self.scored_rows
            expected = positives * (1 - prevalence) ** 2 + (1 - positives) * prevalence ** 2
            if not math.isclose(self.baseline_brier, expected, rel_tol=0.0, abs_tol=1e-12):
                raise ValueError("baseline_training_constant_brier_invalid")

    @property
    def unavailable_reason(self) -> str | None:
        if not self.labeled_rows:
            return "validation_labels_unavailable"
        if not self.scored_rows:
            return "validation_model_coverage_missing"
        if self.validation_dates != self.scored_dates:
            return "validation_dates_incomplete"
        return None


@dataclass(frozen=True, slots=True)
class D25ProbabilityReceipt:
    probability_hash: str
    assessment: D25ProbabilityAssessment
    calibration: ProbabilityCalibration
    trained_at: datetime
    model_count: int = 1
