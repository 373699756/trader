"""Effective date counts for diagnostic and current Tomorrow probability heads."""

from dataclasses import dataclass
from datetime import date

from trader.recommendation.domain.scoring.profile_identity import ScoringProfileId
from trader.training.domain.tomorrow_probability import TomorrowDiagnosticAssessment
from trader.training.domain.v1.learned_rank import V1TrainingSettings
from trader.training.infra.tomorrow.settings import TomorrowFitSettings

PRODUCTION_CALIBRATION_DAYS = 20


@dataclass(frozen=True, slots=True)
class TomorrowDateWindows:
    fitting: int
    early: int = 0
    calibration: int = 20
    assessment: int = 20
    embargo: int = 5

    @property
    def reserve(self) -> int:
        before_calibration = self.early + self.embargo * (2 if self.early else 1)
        return before_calibration + max(PRODUCTION_CALIBRATION_DAYS, self.calibration + self.embargo + self.assessment)

    def partitions(
        self, calibration_end: int, calibration_days: int,
    ) -> tuple[tuple[int, int], tuple[int, int], tuple[int, int]]:
        """Use the same trading-day offsets for fitting and publication verification."""
        calibration_begin = calibration_end - calibration_days
        early_end = calibration_begin - self.embargo
        early_begin = early_end - self.early
        fitting_end = early_begin - (self.embargo if self.early else 0)
        return (
            (fitting_end - self.fitting, fitting_end),
            (early_begin, early_end),
            (calibration_begin, calibration_end),
        )

    def check_dates(
        self,
        calendar: tuple[date, ...],
        source_cutoff: date,
        fitting: tuple[date, ...],
        early: tuple[date, ...],
        calibration: tuple[date, ...],
        diagnostic: TomorrowDiagnosticAssessment,
    ) -> None:
        """Match both heads to the same signal window and its final T+1 maturity day."""
        end = self.fitting + self.reserve
        assessment = end - self.assessment
        if (
            len(calendar) != end + 1 or calendar != tuple(sorted(set(calendar))) or calendar[-1] != source_cutoff
            or diagnostic.assessment_dates != calendar[assessment:end]
        ):
            raise ValueError("tomorrow_probability_artifact_date_windows_invalid")
        for actual, partitions in (
            ((fitting, early, calibration), self.partitions(end, PRODUCTION_CALIBRATION_DAYS)),
            (
                (diagnostic.fitting_dates, diagnostic.early_stopping_dates, diagnostic.calibration_dates),
                self.partitions(assessment - self.embargo, self.calibration),
            ),
        ):
            if actual != tuple(calendar[start:stop] for start, stop in partitions):
                raise ValueError("tomorrow_probability_artifact_date_windows_invalid")


def TomorrowEarlyStoppingDays(profile: ScoringProfileId) -> int:
    return 20 if profile == "v3" else 0


def TomorrowWindows(settings: TomorrowFitSettings) -> TomorrowDateWindows:
    parameters = settings.parameters
    if isinstance(parameters, V1TrainingSettings):
        return TomorrowDateWindows(
            settings.fit_dates, calibration=parameters.calibration_dates, assessment=parameters.validation_dates,
            embargo=parameters.embargo_dates,
        )
    return TomorrowDateWindows(settings.fit_dates, early=TomorrowEarlyStoppingDays(settings.profile))
