"""The adopted model and the session distance to the latest local price history."""

from bisect import bisect_left
from dataclasses import dataclass
from datetime import date

from trader.training.domain.model_publication import HeadTrainingStatus


@dataclass(frozen=True, slots=True)
class ModelOverviewRow:
    head: HeadTrainingStatus
    local_history_cutoff: date | None
    expected_history_cutoff: date | None
    lag_sessions: int | None


def BuildModelOverview(
    heads: tuple[HeadTrainingStatus, ...], current: date | None, dates: tuple[date, ...], today: date,
) -> tuple[ModelOverviewRow, ...]:
    index = bisect_left(dates, today)
    expected = dates[index - 1] if index and today <= dates[-1] else None
    rows: list[ModelOverviewRow] = []
    for head in heads:
        if not head.owned:
            continue
        quality = head.loaded.quality if head.loaded else None
        lag = None
        if quality and current and quality.source_cutoff <= current:
            first, last = bisect_left(dates, quality.source_cutoff), bisect_left(dates, current)
            if last < len(dates) and dates[first] == quality.source_cutoff and dates[last] == current:
                lag = last - first
        rows.append(ModelOverviewRow(head, current, expected, lag))
    return tuple(rows)
