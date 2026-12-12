"""Current-window, point-in-time daily observations for offline studies."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from math import isfinite
from typing import TYPE_CHECKING

from trader.download.domain.company_events import CompanyRiskType
from trader.download.domain.history_revision import HistoryTrainingPoint
from trader.recommendation.domain.market.models import Board
from trader.recommendation.domain.outcomes.prediction_target import PredictionTarget
from trader.recommendation.domain.publication.models import Strategy

if TYPE_CHECKING:
    from trader.training.domain.evaluation.history_qualification import HistoryDayQualification


@dataclass(frozen=True, slots=True)
class StudySecurity:
    code: str
    board: Board
    history: tuple[HistoryTrainingPoint | None, ...]
    industry: str | None
    eligible: bool
    tomorrow_return_pct: float | None
    d25_return_pct: float | None
    confirmed_suspended: bool = False
    limit_pct: float | None = None
    turnover_pct: float | None = None
    company: tuple[tuple[str, float], ...] = ()
    tomorrow_raw_return_pct: float | None = None
    limit_history_pct: tuple[float | None, ...] = ()
    turnover_history_pct: tuple[float | None, ...] = ()
    company_exclusions: tuple[CompanyRiskType, ...] = ()
    announcements_visible: bool = False

    def __post_init__(self) -> None:
        if self.company_exclusions and (self.eligible or len(set(self.company_exclusions)) != len(self.company_exclusions)):
            raise ValueError("study_company_exclusions_invalid")
        if not self.history or len(self.history) > 252 or any(
            value is not None and (not isfinite(value) or value < -100)
            for value in (self.tomorrow_return_pct, self.d25_return_pct, self.tomorrow_raw_return_pct)
        ):
            raise ValueError("study_observation_invalid")
        dates = tuple(point.trade_date for point in self.history if point is not None)
        if (any(left >= right for left, right in zip(dates, dates[1:]))
                or len({name for name, _ in self.company}) != len(self.company)
                or any(not name or not isfinite(value) for name, value in self.company)):
            raise ValueError("study_observation_history_invalid")
        for series, current in (
            (self.limit_history_pct, self.limit_pct), (self.turnover_history_pct, self.turnover_pct),
        ):
            if (series and (len(series) != len(self.history) or series[-1] != current)
                    or current is not None and not isfinite(current)
                    or any(value is not None and not isfinite(value) for value in series)):
                raise ValueError("study_observation_history_invalid")

    def realized(self, strategy: Strategy) -> float | None:
        if strategy is Strategy.D25:
            return self.d25_return_pct
        if strategy is Strategy.TOMORROW:
            return None if self.confirmed_suspended else self.tomorrow_return_pct
        raise ValueError("study_strategy_invalid")

    def hit(self, target: PredictionTarget) -> bool | None:
        if target.strategy is Strategy.TOMORROW and self.confirmed_suspended:
            return False
        realized = self.realized(target.strategy)
        if realized is None:
            return None
        threshold = target.threshold_bps / 100
        hit = realized >= threshold
        if (target.strategy is Strategy.TOMORROW and self.tomorrow_raw_return_pct is not None
                and (self.tomorrow_raw_return_pct >= threshold) != hit):
            return None
        return hit

    @property
    def change_pct(self) -> float | None:
        point = self.history[-1]
        if point is None or not point.raw_close_price or not point.raw_preclose:
            return None
        close, reference = Decimal(str(point.raw_close_price)), Decimal(str(point.raw_preclose))
        return float((close - reference) * 100 / reference)


@dataclass(frozen=True, slots=True)
class StudyDay:
    trade_date: date
    rows: tuple[StudySecurity, ...]
    qualification: HistoryDayQualification

    def __post_init__(self) -> None:
        if self.qualification.trade_date != self.trade_date or len({row.code for row in self.rows}) != len(self.rows):
            raise ValueError("study_day_identity_invalid")
        for row in self.rows:
            current = row.history[-1]
            if current is None:
                if row.eligible or any(point and point.trade_date >= self.trade_date for point in row.history):
                    raise ValueError("study_signal_date_mismatch")
            elif current.trade_date != self.trade_date:
                raise ValueError("study_signal_date_mismatch")


HEAT_GROUPS = ("A", "B", "C", "D", "E", "F")


def StudyHeatPasses(row: StudySecurity, group: str) -> bool:
    """Re-evaluate heat on the initial population before constructing any ranks."""
    if group not in HEAT_GROUPS:
        raise ValueError("unknown_study_heat_group")
    if not row.eligible or row.board not in (Board.MAIN, Board.CHINEXT, Board.STAR):
        return False
    change = row.change_pct
    if change is None:
        return False
    if group == "E":
        return True
    cap = {"A": 6.0, "B": 8.0, "C": 9.0, "D": 9.5, "F": 8.0}[group]
    if change <= cap * (1 if row.board is Board.MAIN else 2):
        return True
    if group != "F":
        return False
    point = row.history[-1]
    if point is None or not point.raw_high or not point.raw_low or not point.raw_close_price:
        return False
    high, low, close = map(lambda value: Decimal(str(value)), (point.raw_high, point.raw_low, point.raw_close_price))
    return low < high and low <= close <= high and (close - low) * 100 > (high - low) * 35
