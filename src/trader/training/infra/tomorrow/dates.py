"""Effective date counts for diagnostic and current Tomorrow probability heads."""

from dataclasses import dataclass

from trader.recommendation.domain.scoring.profile_identity import ScoringProfileId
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
