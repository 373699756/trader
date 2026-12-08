"""The adopted model's price history compared with local and training-date cutoffs."""

from bisect import bisect_left
from dataclasses import dataclass
from datetime import date
from zoneinfo import ZoneInfo

from trader.training.domain.model_publication import HeadTrainingStatus

_SHANGHAI = ZoneInfo("Asia/Shanghai")


@dataclass(frozen=True, slots=True)
class ModelOverviewRow:
    head: HeadTrainingStatus
    local_history_cutoff: date | None
    expected_history_cutoff: date | None
    lag_sessions: int | None
    training_expected_cutoff: date | None
    training_lag_sessions: int | None


def _previous_session(dates: tuple[date, ...], day: date) -> date | None:
    index = bisect_left(dates, day)
    return dates[index - 1] if 0 < index < len(dates) else None


def _session_lag(dates: tuple[date, ...], source: date | None, cutoff: date | None) -> int | None:
    if source is None or cutoff is None or source > cutoff:
        return None
    first, last = bisect_left(dates, source), bisect_left(dates, cutoff)
    if last < len(dates) and dates[first] == source and dates[last] == cutoff:
        return last - first
    return None


def BuildModelOverview(
    heads: tuple[HeadTrainingStatus, ...], current: date | None, dates: tuple[date, ...], today: date,
) -> tuple[ModelOverviewRow, ...]:
    expected = _previous_session(dates, today)
    rows: list[ModelOverviewRow] = []
    for head in heads:
        if not head.owned:
            continue
        quality = head.loaded.quality if head.loaded else None
        source = quality.source_cutoff if quality else None
        training_expected = _previous_session(dates, quality.trained_at.astimezone(_SHANGHAI).date()) if quality else None
        rows.append(ModelOverviewRow(
            head, current, expected, _session_lag(dates, source, current),
            training_expected, _session_lag(dates, source, training_expected),
        ))
    return tuple(rows)
