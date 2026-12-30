"""Causal price and activity signals shared by V9 fitting and live predictions."""

from __future__ import annotations

from dataclasses import dataclass

import numpy as np
from numpy.typing import NDArray

from trader.recommendation.domain.publication.models import Strategy

V9_LOOKBACK = 60
_PERIODS = (3, 5, 10, 20, 60)
V9_FEATURES = (
    "return_1", "opening_gap", "intraday", "range", "close_location", "close_vwap",
    "turnover", "log_amount", "log_volume", "atr20_fraction",
    *(f"{name}_{period}" for period in _PERIODS for name in (
        "return", "close_mean", "volatility", "relative_volume", "relative_amount", "relative_turnover",
    )),
)


@dataclass(frozen=True, slots=True)
class V9Prediction:
    code: str
    expected_excess: float
    rank_score: float
    severe_loss_probability: float


def V9Horizon(strategy: Strategy) -> int:
    if strategy is Strategy.TOMORROW:
        return 1
    if strategy is Strategy.D25:
        return 5
    raise ValueError("v9_invalid_strategy")


def BuildV9Features(windows: NDArray[np.float64]) -> NDArray[np.float64]:
    """Each independent row contains 60 past sessions and the signal session, in that order."""
    if windows.shape[1:] != (V9_LOOKBACK + 1, 7) or not np.isfinite(windows).all() or np.any(windows <= 0):
        raise ValueError("v9_invalid_window")
    opening, high, low, close, volume, amount, turnover = np.moveaxis(windows, 2, 0)
    last = close[:, -1]
    previous = close[:, -2]
    changes = close[:, 1:] / close[:, :-1] - 1
    spread = high - low
    true_range = np.maximum(high[:, 1:], close[:, :-1]) - np.minimum(low[:, 1:], close[:, :-1])
    position = np.divide(
        last - low[:, -1], spread[:, -1], out=np.full_like(last, 0.5), where=spread[:, -1] > 0,
    )
    columns = [
        changes[:, -1], opening[:, -1] / previous - 1, last / opening[:, -1] - 1,
        spread[:, -1] / previous, position, last * volume[:, -1] / amount[:, -1] - 1,
        turnover[:, -1], np.log1p(amount[:, -1]), np.log1p(volume[:, -1]),
        true_range[:, -20:].mean(axis=1) / last,
    ]
    for period in _PERIODS:
        columns.extend((
            last / close[:, -1 - period] - 1,
            last / close[:, -period:].mean(axis=1) - 1,
            changes[:, -period:].std(axis=1, ddof=1),
            *(values[:, -1] / values[:, -1 - period:-1].mean(axis=1) for values in (volume, amount, turnover)),
        ))
    result = np.column_stack(columns)
    if not np.isfinite(result).all() or np.any(np.abs(result) > np.finfo(np.float32).max):
        raise ValueError("v9_nonfinite_features")
    return result


def V9Outcomes(
    strategy: Strategy,
    adjusted_close: NDArray[np.float64],
    adjusted_low: NDArray[np.float64],
    atr_fraction: NDArray[np.float64],
) -> tuple[NDArray[np.float64], NDArray[np.bool_]]:
    """Close-to-close opportunity and adverse path. Both include only lows after entry."""
    horizon = V9Horizon(strategy)
    if (
        adjusted_close.shape != (len(atr_fraction), horizon + 1)
        or adjusted_low.shape != (len(atr_fraction), horizon)
        or not all(np.isfinite(item).all() and np.all(item > 0) for item in (adjusted_close, adjusted_low, atr_fraction))
    ):
        raise ValueError("v9_invalid_outcome")
    anchor = adjusted_close[:, 0]
    exits = adjusted_close[:, 1 if horizon == 1 else 2:]
    returns = exits.mean(axis=1) / anchor - 1
    threshold = 1.5 if horizon == 1 else 2.5
    return returns, adjusted_low.min(axis=1) <= anchor * (1 - threshold * atr_fraction)


__all__ = [
    "V9_LOOKBACK",
    "V9_FEATURES",
    "V9Prediction",
    "V9Horizon",
    "BuildV9Features",
    "V9Outcomes",
]
