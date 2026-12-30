"""Past complete-session sequence windows for Tomorrow V5."""

from collections import deque
from dataclasses import dataclass
from datetime import date

import numpy as np

from trader.download.domain.history_revision import HistoryTrainingRow
from trader.recommendation.domain.market.tomorrow_probability import TOMORROW_FEATURE_NAMES
from trader.recommendation.domain.market.v5.features import (
    SEQUENCE_CHANNELS,
    SEQUENCE_STEPS,
    CalculatePriceVolumeSequence,
    ModelPriceVolumeSequence,
    PriceVolumePoint,
)
from trader.training.infra.price_volume import ProjectSequencePoint


@dataclass(frozen=True, slots=True)
class TomorrowSequenceRows:
    """Retain one copy of each daily step. Only a requested batch becomes a dense matrix."""

    auxiliary: np.ndarray
    starts: np.ndarray
    windows: np.ndarray

    def __len__(self) -> int:
        return len(self.starts)

    @property
    def shape(self) -> tuple[int, int]:
        return len(self), self.auxiliary.shape[1] + SEQUENCE_STEPS * len(SEQUENCE_CHANNELS)

    @property
    def dtype(self) -> np.dtype:
        return self.auxiliary.dtype

    def __getitem__(self, section: slice) -> np.ndarray:
        steps = self.windows[self.starts[section]]
        return np.column_stack((self.auxiliary[section], steps))

    def select(self, section: slice, observed: np.ndarray | None = None) -> "TomorrowSequenceRows":
        auxiliary, starts = self.auxiliary[section], self.starts[section]
        if observed is not None:
            auxiliary, starts = auxiliary[observed], starts[observed]
        return TomorrowSequenceRows(auxiliary, starts, self.windows)


class TomorrowSequenceStore:
    """One contiguous step timeline per stock, independent of sparse signal eligibility."""

    def __init__(self, capacity: int, signal_days: int) -> None:
        signal_days = max(signal_days, 0)
        self._stride = signal_days + SEQUENCE_STEPS - 1
        self._stocks = (capacity + signal_days - 1) // signal_days if signal_days else 0
        self._previous: dict[str, tuple[int, int]] = {}
        self._steps = np.empty((self._stocks * self._stride, len(SEQUENCE_CHANNELS)), dtype=np.float32)
        self._auxiliary = np.empty((capacity, len(TOMORROW_FEATURE_NAMES)), dtype=np.float32)
        self._starts = np.empty(capacity, dtype=np.int64)

    @staticmethod
    def storage_bytes(capacity: int, universe: int) -> int:
        steps = capacity + (SEQUENCE_STEPS - 1) * universe
        return (steps * len(SEQUENCE_CHANNELS) + capacity * len(TOMORROW_FEATURE_NAMES)) * 4 + capacity * 8

    def append(
        self, index: int, code: str, signal: int, auxiliary: tuple[float, ...], values: tuple[float, ...],
    ) -> None:
        stock, previous = self._previous.get(code, (len(self._previous), -SEQUENCE_STEPS))
        if stock >= self._stocks or not 0 <= signal <= self._stride - SEQUENCE_STEPS:
            raise ValueError("tomorrow_history_population_exceeds_manifest")
        start = stock * self._stride + signal
        end = start + SEQUENCE_STEPS
        # Overlap refers to the same immutable, already aligned market dates. Never
        # overwrite a step that an earlier signal will read during a later epoch.
        count = min(signal - previous, SEQUENCE_STEPS)
        width = count * len(SEQUENCE_CHANNELS)
        if count < 1 or len(values) < width:
            raise ValueError("tomorrow_sequence_step_missing")
        self._steps[end - count:end] = np.asarray(values[-width:], dtype=np.float32).reshape(count, -1)
        self._auxiliary[index] = auxiliary
        self._starts[index] = start
        self._previous[code] = stock, signal

    def rows(self, written: int) -> TomorrowSequenceRows:
        width = SEQUENCE_STEPS * len(SEQUENCE_CHANNELS)
        if written:
            windows = np.lib.stride_tricks.sliding_window_view(self._steps.ravel(), width)[::len(SEQUENCE_CHANNELS)]
        else:
            windows = np.empty((0, width), dtype=np.float32)
        return TomorrowSequenceRows(self._auxiliary[:written], self._starts[:written], windows)


def CompletedTomorrowSequence(
    points: deque[PriceVolumePoint] | None, expected_dates: tuple[date, ...], code: str, source_identity: str,
) -> ModelPriceVolumeSequence | None:
    if points is None or len(points) != len(expected_dates) or tuple(point.trade_date for point in points) != expected_dates:
        return None
    return CalculatePriceVolumeSequence(code, tuple(points), expected_dates=expected_dates, source_identity=source_identity)


def AppendTomorrowSequencePoints(
    rolling: dict[str, deque[PriceVolumePoint]], rows: tuple[HistoryTrainingRow, ...], length: int,
) -> None:
    for row in rows:
        projected = ProjectSequencePoint(row.point) if row.point is not None else None
        if projected is None:
            rolling.pop(row.code, None)
        else:
            points = rolling.get(row.code)
            if points is None:
                points = rolling[row.code] = deque(maxlen=length)
            points.append(projected)
