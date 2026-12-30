"""Fit the channel and auxiliary feature transforms shared by TRA models."""

from collections.abc import Callable, Iterable
from typing import Protocol

import numpy as np

from trader.recommendation.domain.market.v5.features import SEQUENCE_CHANNELS, SEQUENCE_STEPS


class TraFeatureRows(Protocol):
    """Read bounded feature slices from dense or overlapping sequence inputs."""

    @property
    def shape(self) -> tuple[int, ...]: ...

    def __len__(self) -> int: ...

    def __getitem__(self, item: slice, /) -> np.ndarray: ...


class TraTrainingRows(Protocol):
    @property
    def features(self) -> TraFeatureRows: ...

    @property
    def labels(self) -> np.ndarray: ...


def _merge_moments(values: np.ndarray, count: int, means: np.ndarray, centered_squares: np.ndarray) -> None:
    """Merge one batch without squaring large uncentered values or modifying the source."""
    offsets = np.subtract(values, values[0], dtype=np.float64)
    center = offsets.mean(axis=0)
    offsets -= center
    delta = (values[0] - means) + center
    weight = len(values) / (count + len(values))
    centered_squares += np.einsum("ij,ij->j", offsets, offsets) + delta**2 * (count * weight)
    means += delta * weight


def FitTraBatchTransforms(batches: Iterable[np.ndarray], auxiliary: int, heartbeat: Callable[[], None]) -> tuple[np.ndarray, np.ndarray]:
    channels = len(SEQUENCE_CHANNELS)
    means = np.zeros(auxiliary + channels, dtype=np.float64)
    centered_squares = np.zeros_like(means)
    rows = 0
    for values in batches:
        heartbeat()
        if not len(values):
            continue
        seq = values[:, auxiliary:].reshape(len(values) * SEQUENCE_STEPS, channels)
        _merge_moments(values[:, :auxiliary], rows, means[:auxiliary], centered_squares[:auxiliary])
        _merge_moments(seq, rows * SEQUENCE_STEPS, means[auxiliary:], centered_squares[auxiliary:])
        rows += len(values)
    if rows == 0:
        raise ValueError("tra_feature_transforms_require_rows")
    divisors = np.asarray([rows] * auxiliary + [rows * SEQUENCE_STEPS] * channels)
    scales = np.sqrt(centered_squares / divisors)
    scales = np.where(scales > 1e-12, scales, 1.0)
    return (
        np.concatenate((means[:auxiliary], np.tile(means[auxiliary:], SEQUENCE_STEPS))),
        np.concatenate((scales[:auxiliary], np.tile(scales[auxiliary:], SEQUENCE_STEPS))),
    )


def FitTraFeatureTransforms(
    matrix: TraTrainingRows, auxiliary: int, batch_size: int, heartbeat: Callable[[], None],
) -> tuple[np.ndarray, np.ndarray]:
    batches = (matrix.features[start:start + batch_size] for start in range(0, len(matrix.labels), batch_size))
    return FitTraBatchTransforms(batches, auxiliary, heartbeat)
