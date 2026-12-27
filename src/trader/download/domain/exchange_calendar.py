"""Bounded extension of the verified Shanghai/Shenzhen trading calendar."""

from bisect import bisect_left, bisect_right
from datetime import date, timedelta

from trader.infra.serialization.canonical_codec import CanonicalDigest

PREDICTION_CALENDAR_SESSIONS = 5

# The verified Sina/AkShare sequence from 1990-12-19 through 2026-12-31.
_HISTORY_DIGEST = "f6c5474c46aeae51259a415a708dc71101aee47cdccee0809af451411e804b32"
# SSE trading rules §2.4.1 and both exchanges' published 2027 closures.
# https://www.sse.com.cn/disclosure/dealinstruc/closed/c/c_20261224_10842072.shtml
# https://www.szse.cn/English/services/trading/calendar/index.html
_CLOSURES = (
    (date(2027, 1, 1), date(2027, 1, 3)),
    (date(2027, 2, 5), date(2027, 2, 14)),
    (date(2027, 4, 3), date(2027, 4, 5)),
    (date(2027, 5, 1), date(2027, 5, 5)),
    (date(2027, 6, 9), date(2027, 6, 9)),
    (date(2027, 9, 15), date(2027, 9, 15)),
    (date(2027, 10, 1), date(2027, 10, 7)),
)


def FutureSessionCount(days: tuple[date, ...], observed_on: date) -> int:
    return len(days) - bisect_right(days, observed_on)


def PreservesCalendar(days: tuple[date, ...], previous: tuple[date, ...]) -> bool:
    """Require the whole existing sequence, including gaps between sessions, to match."""
    if not previous:
        return False
    start = bisect_left(days, previous[0])
    return days[start : start + len(previous)] == previous


def ExtendPublishedCalendar(days: tuple[date, ...], observed_on: date) -> tuple[date, ...]:
    """Use the schedule only after its publication and only on the matching historical prefix."""
    first, last = date(2027, 1, 1), date(2027, 12, 31)
    if (
        not days or not date(2026, 12, 25) <= observed_on <= last or days[-1] >= last
        or FutureSessionCount(days, observed_on) >= PREDICTION_CALENDAR_SESSIONS
    ):
        return days
    start = bisect_left(days, first)
    if CanonicalDigest(days[:start]) != _HISTORY_DIGEST:
        return days
    scheduled = tuple(
        day for offset in range((last - first).days + 1)
        if (day := first + timedelta(days=offset)).weekday() < 5
        and not any(begin <= day <= end for begin, end in _CLOSURES)
    )
    if scheduled[:len(days) - start] != days[start:]:
        raise ValueError("exchange_calendar_conflict")
    return days[:start] + scheduled


__all__ = ["ExtendPublishedCalendar", "FutureSessionCount", "PREDICTION_CALENDAR_SESSIONS", "PreservesCalendar"]
