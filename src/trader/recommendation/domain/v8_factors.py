"""Daily M-2-M feature matrix, in checkpoint order. No labels or execution-day inputs.

Adapted from Johnny-xuan/M2-Alpha features and normalization (Apache-2.0).
This implementation uses bounded NumPy windows and validates the local A-share panel.
"""

from __future__ import annotations

from datetime import date
from math import isfinite

import numpy as np
from numpy.typing import NDArray

from trader.recommendation.domain.v8 import V8_UNIVERSE_SIZE, V8_WINDOW, V8Bar, V8LocalSignal, V8Price, V8Signal

_RETURNS = (1, 2, 3, 5, 10, 20, 30, 60)
_WINDOWS = (5, 10, 20, 30, 60)
_ACTIVITY = (5, 10, 20)
V8_STEPS = 8
V8_FEATURES = (
    *(f"f_ret_{days}" for days in _RETURNS),
    *(f"f_close_ma_{days}" for days in _WINDOWS),
    *(f"f_vol_{days}" for days in _WINDOWS),
    "f_kmid", "f_klen", "f_kup", "f_klow",
    *(f"f_vol_ratio_{days}" for days in _ACTIVITY),
    "f_vol_chg_1", "f_amount_chg_1", "f_turnover_rate", "f_turnover_rate_f",
    "f_volume_ratio", "f_pe_ttm", "f_pb", "f_ps_ttm", "f_mf_net_ratio", "f_mf_big_small_diff",
)


def _validate_bar(bar: V8Price) -> None:
    positive = (bar.low, bar.high, bar.open, bar.close, bar.vwap)
    nonnegative = (bar.vol, bar.amount, bar.turnover_rate)
    numbers: tuple[float, ...] = (*positive, *nonnegative)
    if isinstance(bar, V8Signal):
        numbers += (bar.float_market_cap, bar.pct_chg)
    if isinstance(bar, V8Bar):
        flows = (bar.turnover_rate_f, bar.volume_ratio, bar.buy_sm_amount, bar.buy_lg_amount, bar.buy_elg_amount)
        numbers += (*flows, bar.pre_close, bar.pe_ttm, bar.pb, bar.ps_ttm, bar.net_mf_amount)
    if any(type(value) not in (int, float) or not isfinite(value) for value in numbers):
        raise ValueError("v8_incomplete_factors")
    if min(positive) <= 0 or min(nonnegative) < 0:
        raise ValueError("v8_invalid_factors")
    if isinstance(bar, V8Signal) and (not bar.industry.strip() or bar.float_market_cap <= 0):
        raise ValueError("v8_invalid_factors")
    if isinstance(bar, V8Bar) and (bar.pre_close <= 0 or min(flows) < 0):
        raise ValueError("v8_invalid_factors")
    if not bar.low <= bar.open <= bar.high or not bar.low <= bar.close <= bar.high:
        raise ValueError("v8_invalid_ohlc")
    if (bar.amount == 0) != (bar.vol == 0):
        raise ValueError("v8_invalid_activity")


def SignalBar(bar: V8Price) -> V8Signal:
    if not isinstance(bar, (V8Bar, V8LocalSignal)):
        raise ValueError("v8_signal_missing")
    return bar


def PrepareV8Universe(
    bars: tuple[V8Price, ...],
    signal_date: date,
    eligible_codes: frozenset[str],
) -> tuple[tuple[V8Price, ...], ...]:
    """Take the largest eligible float caps on T, then align only their own past dates."""
    codes: dict[str, list[V8Price]] = {}
    dates: set[date] = set()
    for bar in bars:
        if bar.trade_date > signal_date:
            raise ValueError("v8_future_bar")
        if bar.ts_code not in eligible_codes:
            continue
        if len(bar.ts_code) != 6 or not bar.ts_code.isascii() or not bar.ts_code.isdigit():
            raise ValueError("v8_invalid_code")
        _validate_bar(bar)
        dates.add(bar.trade_date)
        codes.setdefault(bar.ts_code, []).append(bar)
    if len(dates) != V8_WINDOW or max(dates) != signal_date:
        raise ValueError("v8_window_incomplete")
    required = sorted(dates)
    if len(codes) < V8_UNIVERSE_SIZE:
        raise ValueError("v8_universe_incomplete")
    local = not isinstance(next(iter(codes.values()))[0], V8Bar)
    for window in codes.values():
        window.sort(key=lambda bar: bar.trade_date)
        if [bar.trade_date for bar in window] != required:
            raise ValueError("v8_misaligned_window")
        if local:
            if not isinstance(window[-1], V8LocalSignal) or any(isinstance(row, V8Signal) for row in window[:-1]):
                raise ValueError("v8_mixed_sources")
        elif not all(isinstance(row, V8Bar) for row in window):
            raise ValueError("v8_mixed_sources")
    by_cap = sorted(codes, key=lambda code: (-SignalBar(codes[code][-1]).float_market_cap, code))
    return tuple(tuple(codes[code]) for code in sorted(by_cap[:V8_UNIVERSE_SIZE]))


def _activity_ratio(numerator: NDArray[np.float64], denominator: NDArray[np.float64]) -> NDArray[np.float64]:
    return np.divide(numerator, denominator, out=np.full_like(numerator, np.nan), where=denominator != 0)


def _rolling(values: NDArray[np.float64], length: int) -> NDArray[np.float64]:
    return np.lib.stride_tricks.sliding_window_view(values[:, -(length + V8_STEPS - 1):], length, axis=1)


def _supplement(series: tuple[V8Price, ...], index: int) -> tuple[float, ...]:
    bar = series[index]
    if isinstance(bar, V8Bar):
        large = bar.buy_lg_amount + bar.buy_elg_amount
        net = bar.net_mf_amount * 10_000 / (bar.amount * 1_000) if bar.amount else float("nan")
        return (
            bar.turnover_rate_f, bar.volume_ratio, bar.pe_ttm, bar.pb, bar.ps_ttm,
            min(max(net, -5.0), 5.0), (large - bar.buy_sm_amount) / (large + bar.buy_sm_amount + 1),
        )
    signal = series[-1]
    if not isinstance(signal, V8LocalSignal):
        raise ValueError("v8_signal_missing")
    report = signal.financial
    prior = series[index - 5:index]
    # Five-session amount-weighted close location. Flat ranges have no directional evidence.
    recent = series[index - 4:index + 1]
    pressure = sum(
        row.amount * (2 * row.close - row.high - row.low) / (row.high - row.low)
        for row in recent if row.high > row.low
    ) / sum(row.amount for row in recent)
    return (
        bar.turnover_rate * 5 / sum(row.turnover_rate for row in prior),
        bar.vol * 5 / sum(row.vol for row in prior),
        bar.close / report.basic_eps, bar.close / report.book_value_per_share,
        report.revenue_growth_pct, pressure, bar.close / bar.vwap - 1,
    )


def _factors(window: tuple[tuple[V8Price, ...], ...]) -> NDArray[np.float64]:
    close = np.array([[bar.close for bar in series] for series in window], dtype=np.float64)
    volume = np.array([[bar.vol for bar in series] for series in window], dtype=np.float64)
    amount = np.array([[bar.amount for bar in series] for series in window], dtype=np.float64)
    recent = np.array(
        [
            [
                (
                    bar.open, bar.high, bar.low, bar.turnover_rate, *_supplement(series, index),
                )
                for index, bar in enumerate(series[-V8_STEPS:], start=len(series) - V8_STEPS)
            ]
            for series in window
        ],
        dtype=np.float64,
    )
    opening, high, low, turnover, *supplement = np.moveaxis(recent, -1, 0)
    last = close[:, -V8_STEPS:]
    last_volume = volume[:, -V8_STEPS:]
    last_amount = amount[:, -V8_STEPS:]
    changes = close[:, 1:] / close[:, :-1] - 1
    columns = (
        *(last / close[:, -(V8_STEPS + length):-length] - 1 for length in _RETURNS),
        *(last / _rolling(close, length).mean(axis=-1) - 1 for length in _WINDOWS),
        *(_rolling(changes, length).std(axis=-1, ddof=1) for length in _WINDOWS),
        (last - opening) / opening,
        (high - low) / opening,
        (high - np.maximum(opening, last)) / opening,
        (np.minimum(opening, last) - low) / opening,
        *(_activity_ratio(last_volume, _rolling(volume, length).mean(axis=-1)) for length in _ACTIVITY),
        _activity_ratio(last_volume, volume[:, -(V8_STEPS + 1):-1]) - 1,
        _activity_ratio(last_amount, amount[:, -(V8_STEPS + 1):-1]) - 1,
        turnover, *supplement,
    )
    return np.stack(columns, axis=-1)


def BuildV8Features(window: tuple[tuple[V8Price, ...], ...]) -> NDArray[np.float32]:
    """Normalize per day and factor over peers. A zero MAD has no ranking information."""
    with np.errstate(over="raise", invalid="raise", divide="raise"):
        matrix = _factors(window)
        if np.isnan(matrix).all(axis=0).any():
            raise ValueError("v8_empty_factor")
        residual = matrix - np.nanmedian(matrix, axis=0)
        sigma = 1.4826 * np.nanmedian(np.abs(residual), axis=0)
        normalized = np.divide(residual, sigma, out=np.zeros_like(matrix), where=sigma > 0)
        # Only undefined ratios of observed zero-volume periods can be missing at this point.
        normalized[np.isnan(normalized)] = 0
        return np.clip(normalized, -5, 5).astype(np.float32)
