"""The model and market times used to produce one recommendation list."""

from bisect import bisect_left
from dataclasses import dataclass
from datetime import date, datetime

from trader.recommendation.domain.publication.models import Strategy
from trader.training.domain.model_quality import ModelQuality


@dataclass(frozen=True, slots=True)
class LoadedForecastModel:
    strategy: Strategy
    model_hash: str
    quality: ModelQuality


@dataclass(frozen=True, slots=True)
class ModelUse:
    model_hash: str
    quality: ModelQuality
    generated_at: datetime
    adopted_at: datetime
    quote_as_of: datetime
    prediction_dates: tuple[date, ...]

    def __post_init__(self) -> None:
        if (
            len(self.model_hash) != 64 or any(c not in "0123456789abcdef" for c in self.model_hash)
            or any(at.utcoffset() is None for at in (self.generated_at, self.adopted_at, self.quote_as_of))
            or tuple(sorted(set(self.prediction_dates))) != self.prediction_dates
        ):
            raise ValueError("invalid_freeze_model_use")

    def verify(self, strategy: Strategy, signal_date: date, scoring_model: str) -> None:
        if (
            scoring_model.rsplit(":", 1)[-1] != self.model_hash
            or self.prediction_dates and (
                self.prediction_dates[0] <= signal_date or len(self.prediction_dates) != (1 if strategy is Strategy.TOMORROW else 4)
            )
        ):
            raise ValueError("freeze_model_use_identity_mismatch")


def PredictionDates(strategy: Strategy, signal_date: date, calendar: tuple[date, ...]) -> tuple[date, ...]:
    """Return only complete target windows on the published exchange calendar."""
    index = bisect_left(calendar, signal_date)
    if index == len(calendar) or calendar[index] != signal_date:
        return ()
    if strategy is Strategy.TOMORROW:
        return calendar[index + 1:index + 2]
    if strategy is Strategy.D25 and index + 5 < len(calendar):
        return calendar[index + 2:index + 6]
    return ()
