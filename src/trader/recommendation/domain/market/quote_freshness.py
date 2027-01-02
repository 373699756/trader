"""Quote eligibility age, distinct from the actual age shown in diagnostics."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import TYPE_CHECKING
from zoneinfo import ZoneInfo

_SHANGHAI = ZoneInfo("Asia/Shanghai")

if TYPE_CHECKING:
    from trader.recommendation.domain.market.models import MarketQuote
    from trader.recommendation.domain.publication.preview import PreviewContext


@dataclass(frozen=True)
class QuoteSessionTimes:
    morning_open: int
    morning_close: int
    afternoon_open: int
    afternoon_close: int

    def __post_init__(self) -> None:
        values = (self.morning_open, self.morning_close, self.afternoon_open, self.afternoon_close)
        if any(type(value) is not int for value in values) or not (
            0 <= self.morning_open < self.morning_close < self.afternoon_open < self.afternoon_close <= 15 * 60
        ):
            raise ValueError("quote sessions must be ordered and end no later than the formal freeze")


DEFAULT_QUOTE_SESSION_TIMES = QuoteSessionTimes(570, 690, 780, 900)
MAX_CANDIDATE_QUOTE_AGE_SECONDS = 30.0


def IsProvisionalClose(quote: MarketQuote, observed_at: datetime) -> bool:
    """The first two provider clock ticks can still contain pre-auction prices.

    Only a freshly received row can end this guard. Waiting with the same
    cached row must never promote it to a closing observation.
    """
    return (
        not quote.is_suspended and quote.price is not None
        and IsProvisionalCloseTime(quote.source_time, quote.received_time, observed_at)
    )


def IsProvisionalCloseTime(source_time: datetime, received_time: datetime, observed_at: datetime) -> bool:
    observed = observed_at.astimezone(_SHANGHAI)
    close = _at_minute(observed, 900)
    return (
        observed >= close
        and 0 <= (source_time - close).total_seconds() < 2
        and (received_time - close).total_seconds() < 30
    )


def QuoteSnapshotTime(
    observed_at: datetime, *, sessions: QuoteSessionTimes = DEFAULT_QUOTE_SESSION_TIMES,
) -> datetime | None:
    """Return the fixed same-day quote anchor outside continuous trading."""
    if observed_at.utcoffset() is None:
        raise ValueError("quote snapshot time requires a timezone-aware timestamp")
    observed = observed_at.astimezone(_SHANGHAI)
    current = observed.hour * 60 + observed.minute
    if current >= 900:
        return _at_minute(observed, 900)
    if sessions.morning_close <= current < sessions.afternoon_open:
        return _at_minute(observed, sessions.morning_close)
    if current >= sessions.afternoon_close:
        return _at_minute(observed, sessions.afternoon_close)
    return None


def QuoteFreshnessAgeSeconds(
    source_time: datetime, observed_at: datetime, *, preview_context: PreviewContext | None = None,
    sessions: QuoteSessionTimes = DEFAULT_QUOTE_SESSION_TIMES,
) -> float:
    """Exclude the lunch break from age and retain same-day closing quotes."""
    if source_time.utcoffset() is None or observed_at.utcoffset() is None:
        raise ValueError("quote freshness requires timezone-aware timestamps")
    if preview_context is not None:
        return 0.0 if preview_context.accepts_quote(source_time, observed_at) else float("inf")
    source = source_time.astimezone(_SHANGHAI)
    observed = observed_at.astimezone(_SHANGHAI)
    if source > observed or source.date() != observed.date():
        return float("inf")
    source_minute = source.hour * 60 + source.minute
    if observed.hour >= 15:
        # At the formal close a short wall-clock age is no longer proof of a closing quote.
        return 0.0 if source.hour >= 15 else float("inf")
    if source_minute >= sessions.afternoon_close:
        return 0.0
    elapsed = (observed - source).total_seconds()
    if observed.hour * 60 + observed.minute < sessions.morning_close or source_minute >= sessions.afternoon_open:
        return elapsed
    lunch_start = _at_minute(observed, sessions.morning_close)
    lunch_end = _at_minute(observed, sessions.afternoon_open)
    lunch_seconds = max(0.0, (min(observed, lunch_end) - max(source, lunch_start)).total_seconds())
    return elapsed - lunch_seconds


def _at_minute(observed: datetime, minute: int) -> datetime:
    return observed.replace(hour=minute // 60, minute=minute % 60, second=0, microsecond=0)


__all__ = [
    "DEFAULT_QUOTE_SESSION_TIMES",
    "MAX_CANDIDATE_QUOTE_AGE_SECONDS",
    "IsProvisionalClose",
    "IsProvisionalCloseTime",
    "QuoteFreshnessAgeSeconds",
    "QuoteSessionTimes",
    "QuoteSnapshotTime",
]
