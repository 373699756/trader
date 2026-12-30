"""Daily history values and deterministic historical feature calculations."""

from __future__ import annotations

import math
import statistics
from collections.abc import Callable, Mapping
from dataclasses import KW_ONLY, dataclass
from enum import Enum

from trader.recommendation.domain.market.feature_contracts import V2_D25_MAX_HISTORY

_ANCHOR_HORIZONS = (1, 3, 5, 10, *range(20, V2_D25_MAX_HISTORY), 40, 60, 120, 250)


class PriceAdjustment(str, Enum):
    RAW = "raw"
    QFQ = "qfq"


class HistorySessionKind(str, Enum):
    TRADING = "trading"
    SUSPENDED = "suspended"
    ESTIMATED = "estimated"


class HistoryAdjustmentError(ValueError):
    """A qfq-only feature boundary received raw historical prices."""


@dataclass(frozen=True, slots=True)
class DailyBar:
    """Daily prices with actual volume in shares, amount in yuan and turnover in percentage points."""

    trade_date: str
    open_price: float
    close: float
    high: float
    low: float
    volume: float
    amount: float
    pct_change: float
    turnover_rate: float | None = None
    _: KW_ONLY
    adjustment: PriceAdjustment
    source: str
    session_kind: HistorySessionKind = HistorySessionKind.TRADING
    qfq_reconstructed: bool = False

    @property
    def has_observed_qfq_close(self) -> bool:
        return (
            self.adjustment is PriceAdjustment.QFQ
            and self.session_kind is HistorySessionKind.TRADING
            and not self.qfq_reconstructed
        )

    def __post_init__(self) -> None:
        if not isinstance(self.adjustment, PriceAdjustment):
            raise TypeError("daily bar adjustment must be a PriceAdjustment")
        if not isinstance(self.session_kind, HistorySessionKind):
            raise TypeError("daily bar session kind must be a HistorySessionKind")
        if not self.trade_date:
            raise ValueError("daily bar trade_date is required")
        if not self.source.strip():
            raise ValueError("daily bar source is required")


def RequireQfqHistory(histories: Mapping[str, tuple[DailyBar, ...]]) -> None:
    for code, bars in histories.items():
        raw_sources = sorted({bar.source for bar in bars if bar.adjustment is not PriceAdjustment.QFQ})
        if raw_sources:
            raise HistoryAdjustmentError(
                f"historical feature input requires qfq prices: {code} received raw data from {','.join(raw_sources)}"
            )


@dataclass(frozen=True, slots=True)
class HistoryProfile:
    """Precomputed history metrics reused by feature extraction."""

    moving_average_5d: float | None
    moving_average_10d: float | None
    moving_average_20d: float | None
    moving_average_60d: float | None
    ma20_slope_pct: float | None
    atr20_pct: float | None
    average_volume_5d: float | None
    average_amount_5d: float | None
    high_20d: float | None
    volatility_20d: float | None
    max_drawdown_20d: float | None
    median_amount_20d: float | None
    average_amount_20d: float | None
    amihud_20d: float | None
    median_turnover_20d: float | None
    upward_consistency_20d: float | None


@dataclass(frozen=True, slots=True)
class HistoryContext:
    """Compact long-lookback state retained alongside the 20 raw bars."""

    profile: HistoryProfile
    previous_profile: HistoryProfile | None
    latest_trade_date: str
    sample_count: int
    return_anchors: tuple[tuple[int, float], ...]
    unobserved_close_offsets: tuple[int, ...]

    def return_pct(self, days: int, current_price: float | None, observation_date: str) -> float | None:
        start = self.anchor_price(days, observation_date)
        if start is None or start <= 0 or current_price is None or current_price <= 0:
            return None
        return (current_price / start - 1.0) * 100.0

    def anchor_price(self, days: int, observation_date: str) -> float | None:
        return self._anchor_price(days, observation_date, dict(self.return_anchors))

    def anchor_prices(self, horizons: tuple[int, ...], observation_date: str) -> tuple[tuple[int, float | None], ...]:
        prices = dict(self.return_anchors)
        return tuple((days, self._anchor_price(days, observation_date, prices)) for days in horizons)

    def _anchor_price(self, days: int, observation_date: str, prices: Mapping[int, float]) -> float | None:
        # The live quote is today's bar. Published history normally ends yesterday;
        # a same-day published bar must instead be skipped before counting lags.
        if days < 1 or self.latest_trade_date > observation_date:
            return None
        offset = days if self.latest_trade_date == observation_date else days - 1
        price = prices.get(offset)
        return price if price is not None and price > 0.0 else None


def BuildHistoryContext(
    bars: tuple[DailyBar, ...],
    *,
    lookback_sessions: int = 61,
    summarize: Callable[[tuple[DailyBar, ...]], HistoryProfile] | None = None,
) -> HistoryContext:
    """Build a bounded summary with anchors required by the selected profile."""

    if lookback_sessions < 1:
        raise ValueError("history context lookback must be positive")
    ordered = tuple(sorted(bars, key=lambda item: item.trade_date))[-lookback_sessions:]
    offsets = {
        0,
        *(days - 1 for days in _ANCHOR_HORIZONS),
        *_ANCHOR_HORIZONS,
    }
    anchors = tuple(
        (offset, ordered[-offset - 1].close)
        for offset in sorted(offsets)
        if len(ordered) > offset and ordered[-offset - 1].close > 0
    )
    summarize_metrics = SummarizeHistoryMetrics if summarize is None else summarize
    return HistoryContext(
        profile=summarize_metrics(ordered),
        previous_profile=summarize_metrics(ordered[:-1]) if len(ordered) > 1 else None,
        latest_trade_date=ordered[-1].trade_date if ordered else "",
        sample_count=len(ordered),
        return_anchors=anchors,
        unobserved_close_offsets=tuple(offset for offset, _ in anchors if not ordered[-offset - 1].has_observed_qfq_close),
    )


def SummarizeHistoryMetrics(bars: tuple[DailyBar, ...]) -> HistoryProfile:
    """Compute all history metrics used by FeatureBuilder in one local pass."""

    ma5 = _moving_average_from_tail(bars, 5)
    ma10 = _moving_average_from_tail(bars, 10)
    ma20 = _moving_average_from_tail(bars, 20)
    ma60 = _moving_average_from_tail(bars, 60)
    prior_ma20 = _moving_average_from_tail(bars[:-5], 20) if len(bars) >= 25 else None
    ma20_slope = (
        (ma20 / prior_ma20 - 1.0) * 100.0 if ma20 is not None and prior_ma20 is not None and prior_ma20 > 0.0 else None
    )
    atr20 = AverageTrueRangePct(bars)
    volumes = tuple(bar.volume for bar in bars[-5:])
    volume_5d = (
        sum(volumes) / 5.0
        if len(volumes) == 5 and all(math.isfinite(value) and value >= 0.0 for value in volumes)
        else None
    )
    amount_5d = _nonnegative_average(tuple(bar.amount for bar in bars[-5:]), 5)
    high_20d = max((bar.high for bar in bars[-20:] if bar.high > 0.0), default=None) if len(bars) >= 20 else None

    window_20 = bars[-20:] if len(bars) >= 20 else bars[:]
    return_window_20 = bars[-21:] if len(bars) >= 21 else bars[:]
    if len(window_20) < 20:
        volatility = None
        max_drawdown = None
        median_amount = None
        average_amount = None
        amihud = None
        median_turnover = None
        upward_consistency = None
    else:
        returns: list[float] = []
        close_peaks = []
        valid_amounts: list[float] = []
        valid_turnover: list[float] = []
        values = list(window_20)
        for previous, current in zip(return_window_20[:-1], return_window_20[1:], strict=True):
            if previous.close > 0 and current.close > 0:
                returns.append((current.close / previous.close - 1.0) * 100.0)
        for bar in values:
            if bar.close > 0:
                close_peaks.append(bar.close)
            if math.isfinite(bar.amount) and bar.amount >= 0:
                valid_amounts.append(bar.amount)
            if bar.turnover_rate is not None and math.isfinite(bar.turnover_rate) and bar.turnover_rate > 0:
                valid_turnover.append(bar.turnover_rate)
        volatility = statistics.pstdev(returns) if len(returns) == 20 else None
        finite_changes = [bar.pct_change for bar in values if math.isfinite(bar.pct_change)]
        upward_consistency = (
            100.0 * sum(value > 0 for value in finite_changes) / 20 if len(finite_changes) == 20 else None
        )

        if close_peaks:
            peak = -math.inf
            drawdown = 0.0
            for close in close_peaks:
                peak = max(peak, close)
                drawdown = min(drawdown, (close / peak - 1.0) * 100.0)
            max_drawdown = drawdown if math.isfinite(peak) else None
        else:
            max_drawdown = None
        median_amount = statistics.median(valid_amounts) if len(valid_amounts) == 20 else None
        average_amount = sum(valid_amounts) / 20.0 if len(valid_amounts) == 20 else None
        amihud = _amihud_average(values)
        median_turnover = statistics.median(valid_turnover) if len(valid_turnover) == 20 else None

    return HistoryProfile(
        moving_average_5d=ma5,
        moving_average_10d=ma10,
        moving_average_20d=ma20,
        moving_average_60d=ma60,
        ma20_slope_pct=ma20_slope,
        atr20_pct=atr20,
        average_volume_5d=volume_5d,
        average_amount_5d=amount_5d,
        high_20d=high_20d,
        volatility_20d=volatility,
        max_drawdown_20d=max_drawdown,
        median_amount_20d=median_amount,
        average_amount_20d=average_amount,
        amihud_20d=amihud,
        median_turnover_20d=median_turnover,
        upward_consistency_20d=upward_consistency,
    )


def ReturnPct(bars: tuple[DailyBar, ...], days: int, current_price: float | None = None) -> float | None:
    if days < 1 or len(bars) < days + 1:
        return None
    end = current_price if current_price is not None else bars[-1].close
    start = bars[-days - 1].close
    if start <= 0 or end <= 0:
        return None
    return (end / start - 1.0) * 100.0


def MovingAverage(bars: tuple[DailyBar, ...], days: int) -> float | None:
    if days < 1 or len(bars) < days:
        return None
    closes = [bar.close for bar in bars[-days:] if bar.close > 0]
    return sum(closes) / days if len(closes) == days else None


def _moving_average_from_tail(bars: tuple[DailyBar, ...], days: int) -> float | None:
    if len(bars) < days:
        return None
    if days < 1:
        return None
    closes = tuple(bar.close for bar in bars[-days:])
    if any(bar <= 0 for bar in closes):
        return None
    return sum(closes) / float(days)


def VolatilityPct(bars: tuple[DailyBar, ...], days: int = 20) -> float | None:
    if len(bars) < days + 1:
        return None
    returns: list[float] = []
    for previous, current in zip(bars[-days - 1 : -1], bars[-days:], strict=True):
        if previous.close > 0 and current.close > 0:
            returns.append((current.close / previous.close - 1.0) * 100.0)
    return statistics.pstdev(returns) if len(returns) == days else None


def MaximumDrawdownPct(bars: tuple[DailyBar, ...], days: int = 20) -> float | None:
    if len(bars) < days:
        return None
    peak = -math.inf
    drawdown = 0.0
    for bar in bars[-days:]:
        if bar.close <= 0:
            continue
        peak = max(peak, bar.close)
        drawdown = min(drawdown, (bar.close / peak - 1.0) * 100.0)
    return drawdown if math.isfinite(peak) else None


def AverageTrueRangePct(bars: tuple[DailyBar, ...], days: int = 20) -> float | None:
    if len(bars) < days + 1:
        return None
    values: list[float] = []
    for previous, current in zip(bars[-days - 1 : -1], bars[-days:], strict=True):
        if previous.close <= 0.0:
            return None
        true_range = max(
            current.high - current.low,
            abs(current.high - previous.close),
            abs(current.low - previous.close),
        )
        if not math.isfinite(true_range) or true_range < 0.0:
            return None
        values.append(true_range / previous.close * 100.0)
    return sum(values) / days if len(values) == days else None


def _nonnegative_average(values: tuple[float, ...], required: int) -> float | None:
    finite = tuple(value for value in values if math.isfinite(value) and value >= 0.0)
    return sum(finite) / required if len(finite) == required else None


def _amihud_average(bars: list[DailyBar]) -> float | None:
    if len(bars) != 20:
        return None
    values: list[float] = []
    for bar in bars:
        if (
            bar.session_kind is HistorySessionKind.ESTIMATED
            or not math.isfinite(bar.pct_change)
            or not math.isfinite(bar.amount)
            or bar.amount < 0.0
        ):
            return None
        if bar.amount == 0.0:
            if bar.session_kind is not HistorySessionKind.SUSPENDED or bar.pct_change != 0.0:
                return None
            values.append(0.0)
            continue
        if bar.session_kind is HistorySessionKind.SUSPENDED:
            return None
        value = abs(bar.pct_change / 100.0) / max(bar.amount / 1_000_000.0, 1e-9)
        if not math.isfinite(value):
            return None
        values.append(value)
    average = sum(values) / 20.0
    return average if math.isfinite(average) else None


def MedianAmount(bars: tuple[DailyBar, ...], days: int = 20) -> float | None:
    if len(bars) < days:
        return None
    values = [bar.amount for bar in bars[-days:] if math.isfinite(bar.amount) and bar.amount >= 0]
    return statistics.median(values) if len(values) == days else None


def UpwardConsistency(bars: tuple[DailyBar, ...], days: int = 20) -> float | None:
    if len(bars) < days:
        return None
    values = [bar.pct_change for bar in bars[-days:] if math.isfinite(bar.pct_change)]
    return 100.0 * sum(value > 0 for value in values) / days if len(values) == days else None


__all__ = [
    "DailyBar",
    "HistoryAdjustmentError",
    "HistoryContext",
    "PriceAdjustment",
    "HistorySessionKind",
    "AverageTrueRangePct",
    "BuildHistoryContext",
    "MaximumDrawdownPct",
    "HistoryProfile",
    "MedianAmount",
    "MovingAverage",
    "SummarizeHistoryMetrics",
    "ReturnPct",
    "RequireQfqHistory",
    "UpwardConsistency",
    "VolatilityPct",
]
