"""Read the startup calendar, without network, writes or publication adoption."""

from bisect import bisect_left
from collections.abc import Callable
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from typing import Literal
from zoneinfo import ZoneInfo

from trader.download.domain.prepared_reference import PreparedReference
from trader.recommendation.application.ports.runtime import TradingCalendarUnavailableError
from trader.recommendation.domain.outcomes.models import OutcomeHorizons
from trader.recommendation.domain.publication.model_use import PredictionDates
from trader.recommendation.domain.publication.models import Strategy

_MAX_AGE_DAYS = 30
_CoverageState = Literal["ready", "expiring", "d25_incomplete", "windows_incomplete", "unavailable"]


@dataclass(frozen=True, slots=True)
class CalendarCoverage:
    state: _CoverageState
    through: date
    signal_date: date | None = None
    remaining_sessions: int | None = None
    tomorrow_dates: tuple[date, ...] = ()
    d25_dates: tuple[date, ...] = ()


def _checked_day(reference: PreparedReference, now: datetime, max_age: timedelta) -> date:
    if now.utcoffset() is None:
        raise TradingCalendarUnavailableError("published_calendar_clock_naive")
    local = now.astimezone(ZoneInfo("Asia/Shanghai"))
    if reference.checked_at > local or local - reference.checked_at > max_age or local.date() > reference.open_dates[-1]:
        raise TradingCalendarUnavailableError("published_calendar_unavailable")
    return local.date()


def MeasureCalendarCoverage(reference: PreparedReference, measured_at: datetime) -> CalendarCoverage:
    """Use the current or next session of the calendar bound at startup."""
    days = reference.open_dates
    try:
        today = _checked_day(reference, measured_at, timedelta(days=_MAX_AGE_DAYS))
    except TradingCalendarUnavailableError:
        return CalendarCoverage("unavailable", days[-1])
    if today < days[0]:
        return CalendarCoverage("unavailable", days[-1])
    index = bisect_left(days, today)
    signal = days[index]
    remaining = len(days) - index - 1
    tomorrow = PredictionDates(Strategy.TOMORROW, signal, days)
    d25 = PredictionDates(Strategy.D25, signal, days)
    state: _CoverageState = "ready"
    if not tomorrow:
        state = "windows_incomplete"
    elif not d25:
        state = "d25_incomplete"
    elif remaining < 2 * OutcomeHorizons(Strategy.D25)[-1]:
        # Give one full D25 horizon of notice before the first incomplete window.
        state = "expiring"
    return CalendarCoverage(state, days[-1], signal, remaining, tomorrow, d25)


class ChinaTradingCalendar:
    def __init__(
        self,
        reference: Callable[[], PreparedReference | None],
        *,
        now: Callable[[], datetime],
        max_cache_age_days: int = _MAX_AGE_DAYS,
    ) -> None:
        self._reference = reference
        self._now = now
        self._max_age = timedelta(days=max_cache_age_days)

    def open_dates(self) -> tuple[date, ...]:
        reference = self._reference()
        if reference is None:
            raise TradingCalendarUnavailableError("published_calendar_unavailable")
        _checked_day(reference, self._now(), self._max_age)
        return reference.open_dates

    def is_trading_day(self, day: date) -> bool:
        dates = self.open_dates()
        if day < dates[0] or day > dates[-1]:
            raise TradingCalendarUnavailableError("published_calendar_outside_coverage")
        return day in dates

    def session_distance(self, start: str, end: str) -> int | None:
        try:
            first, last = date.fromisoformat(start), date.fromisoformat(end)
            dates = self.open_dates()
        except (TradingCalendarUnavailableError, ValueError):
            return None
        if first > last or first < dates[0] or last > dates[-1]:
            return None
        return sum(first < day <= last for day in dates)


__all__ = ["CalendarCoverage", "ChinaTradingCalendar", "MeasureCalendarCoverage"]
