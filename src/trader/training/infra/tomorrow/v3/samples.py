"""Maintain V3's prior-session inputs while scanning the shared Tomorrow rows."""

import math
from collections import deque
from dataclasses import dataclass, field

from trader.download.domain.history_revision import HistoryTrainingPoint, HistoryTrainingRow
from trader.recommendation.domain.market.v3.tomorrow_features import V3_PRIOR_SESSIONS, BuildV3Signals


def _close(point: HistoryTrainingPoint) -> float | None:
    if point.qfq_reconstruction_anchor is not None:
        return None
    return point.qfq_close_price


@dataclass(slots=True)
class _Prior:
    last: int = -1
    closes: deque[float | None] = field(default_factory=lambda: deque(maxlen=V3_PRIOR_SESSIONS))
    volumes: deque[float | None] = field(default_factory=lambda: deque(maxlen=5))

    def align(self, index: int) -> None:
        """A missing session still consumes its place in both lookbacks."""
        missing = index - self.last - 1
        if missing > 0:
            gaps = (None,) * min(missing, V3_PRIOR_SESSIONS)
            self.closes.extend(gaps)
            self.volumes.extend(gaps)
            self.last = index - 1


class V3SampleHistory:
    def __init__(self) -> None:
        self._history: dict[str, _Prior] = {}

    def signals(self, code: str, index: int, point: HistoryTrainingPoint) -> tuple[float, ...]:
        prior = self._history.get(code)
        if prior is None:
            prior = self._history[code] = _Prior()
        prior.align(index)
        values = BuildV3Signals(tuple(prior.closes), tuple(prior.volumes), _close(point), point.raw_volume)
        return tuple(math.nan if value is None else value for value in values)

    def append(self, index: int, rows: tuple[HistoryTrainingRow, ...]) -> None:
        for row in rows:
            if row.cell_status != "complete" or row.point is None:
                continue
            prior = self._history.get(row.code)
            if prior is None:
                prior = self._history[row.code] = _Prior()
            prior.align(index)
            prior.closes.append(_close(row.point))
            prior.volumes.append(row.point.raw_volume)
            prior.last = index
