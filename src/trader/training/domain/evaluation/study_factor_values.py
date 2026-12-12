"""Daily signals and separate, completed-session baselines for historical indicators."""

from __future__ import annotations

import math
from collections.abc import Callable
from dataclasses import dataclass
from decimal import ROUND_HALF_UP, Decimal
from statistics import fmean, median, pstdev

from trader.download.domain.history_revision import HistoryTrainingPoint
from trader.recommendation.domain.market.factors import Clamp
from trader.recommendation.domain.market.feature_contracts import DecimalReturn
from trader.training.domain.evaluation.factor_diagnostics import PopulationPearson
from trader.training.domain.evaluation.study_inputs import StudySecurity


class _MissingInputError(Exception):
    """A formula needs an unobserved or undefined operand."""


def _value(value: float | None) -> float:
    if value is None or not math.isfinite(value):
        raise _MissingInputError
    return value


def _positive(value: float | None) -> float:
    result = _value(value)
    if result <= 0:
        raise _MissingInputError
    return result


def _ratio(numerator: float, denominator: float) -> float:
    return numerator / _positive(denominator)


def _change(end: float, start: float) -> float:
    return _value(DecimalReturn(end, start)) * 100


def _correlation(left: tuple[float, ...], right: tuple[float, ...]) -> float:
    return _value(PopulationPearson(tuple(zip(left, right, strict=True))))


def _slope(values: tuple[float, ...]) -> float:
    center = (len(values) - 1) / 2
    return sum((index - center) * value for index, value in enumerate(values)) / sum(
        (index - center) ** 2 for index in range(len(values))
    )


def _drawdown(values: tuple[float, ...]) -> float:
    peak, worst = values[0], 0.0
    for value in values:
        peak = max(peak, value)
        worst = min(worst, _change(value, peak))
    return worst


@dataclass(frozen=True, slots=True)
class SignalWindow:
    row: StudySecurity

    def point(self, lag: int = 0) -> HistoryTrainingPoint:
        if lag >= len(self.row.history) or (point := self.row.history[-1 - lag]) is None:
            raise _MissingInputError
        return point

    def close(self, lag: int = 0) -> float:
        return _positive(self.point(lag).qfq_close_price)

    def series(self, field: Callable[[int], float], days: int, lag: int = 0) -> tuple[float, ...]:
        return tuple(field(index) for index in reversed(range(lag, lag + days)))

    def momentum(self, days: int, lag: int = 0) -> float:
        return _change(self.close(lag), self.close(days + lag))

    def daily(self, lag: int = 0) -> float:
        return self.momentum(1, lag)

    def mean(self, days: int, lag: int = 1) -> float:
        return fmean(self.series(self.close, days, lag))

    def volume(self, lag: int = 0) -> float:
        return _value(self.point(lag).raw_volume)

    def volume_ratio(self, days: int) -> float:
        return _ratio(self.volume(), fmean(self.series(self.volume, days, 1)))

    def amount(self, lag: int = 0) -> float:
        return _value(self.point(lag).qfq_amount)

    def amount_ratio(self, days: int) -> float:
        return _ratio(self.amount(), fmean(self.series(self.amount, days, 1)))

    def turnover(self, lag: int = 0) -> float:
        if not lag:
            return _positive(self.row.turnover_pct)
        if lag >= len(self.row.turnover_history_pct):
            raise _MissingInputError
        return _positive(self.row.turnover_history_pct[-1 - lag])

    def high(self, lag: int = 0) -> float:
        return _positive(self.point(lag).qfq_high)

    def low(self, lag: int = 0) -> float:
        return _positive(self.point(lag).qfq_low)

    def opening(self, lag: int = 0) -> float:
        return _positive(self.point(lag).qfq_open)

    def candle(self, lag: int = 0) -> tuple[float, float, float, float]:
        point = self.point(lag)
        opening, close = _positive(point.raw_open), _positive(point.raw_close_price)
        high, low = _positive(point.raw_high), _positive(point.raw_low)
        if not low <= min(opening, close) <= max(opening, close) <= high:
            raise _MissingInputError
        return opening, close, high, low

    def body(self, lag: int = 0) -> float:
        return _change(self.close(lag), self.opening(lag))

    def location(self, lag: int = 0) -> float:
        point = self.point(lag)
        close = _positive(point.raw_close_price)
        high, low = _positive(point.raw_high), _positive(point.raw_low)
        if not low <= close <= high:
            raise _MissingInputError
        return _ratio(close - low, high - low) * 100

    def shadow(self, upper: bool) -> float:
        opening, close, high, low = self.candle()
        return _ratio(high - max(opening, close) if upper else min(opening, close) - low, high - low)

    def prior_high(self, days: int) -> float:
        return max(self.series(self.high, days, 1))

    def amplitude(self, lag: int = 0) -> float:
        high, low = self.high(lag), self.low(lag)
        if low > high:
            raise _MissingInputError
        return 100 * (high - low) / self.close(lag + 1)

    def true_range(self, lag: int = 0) -> float:
        previous = self.close(lag + 1)
        high, low = self.high(lag), self.low(lag)
        if low > high:
            raise _MissingInputError
        return 100 * max(high - low, abs(high - previous), abs(low - previous)) / previous

    def volatility(self, days: int, lag: int = 1) -> float:
        return pstdev(self.series(self.daily, days, lag))

    def gap(self, lag: int = 0) -> float:
        return _change(self.opening(lag), self.close(lag + 1))

    def limit_price(self, lag: int = 0, *, lower: bool = False) -> Decimal:
        # The applicable rule must be supplied for that exact session. No board defaults.
        if lag and lag >= len(self.row.limit_history_pct):
            raise _MissingInputError
        pct = _positive(self.row.limit_history_pct[-1 - lag] if lag else self.row.limit_pct)
        reference = Decimal(str(_positive(self.point(lag).raw_preclose)))
        multiplier = Decimal(1) + Decimal(str(pct)) / (-100 if lower else 100)
        return (reference * multiplier).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)

    def limit_up(self, lag: int = 0) -> float:
        return float(Decimal(str(_positive(self.point(lag).raw_close_price))) == self.limit_price(lag))

    def limit_down(self) -> float:
        return float(Decimal(str(_positive(self.point().raw_close_price))) == self.limit_price(lower=True))

    def streak(self, field: Callable[[int], float], maximum: int = 20) -> float:
        for lag in range(maximum):
            if field(lag) <= 0:
                return float(lag)
        return float(maximum)

    def company_value(self, key: str) -> float:
        return _value(next((value for name, value in self.row.company if name == key), None))


@dataclass(frozen=True, slots=True)
class DailyFormula:
    name: str
    family: str
    sessions: int
    calculate: Callable[[SignalWindow], float]

    def value(self, row: StudySecurity) -> float | None:
        try:
            return _value(self.calculate(SignalWindow(row)))
        except _MissingInputError:
            return None


def _price_volume_confirmation(window: SignalWindow) -> float:
    gain = window.momentum(5)
    ratio = _ratio(_value(window.point().raw_amount), median(window.series(window.amount, 20, 1)))
    return Clamp(50 + ((gain > 0) - (gain < 0)) * Clamp(ratio * 50) / 2)


def _divergence(window: SignalWindow) -> float:
    gain = window.momentum(5)
    ratio = _ratio(_value(window.point().raw_amount), median(window.series(window.amount, 20, 1)))
    return float((gain > 0 and ratio < 0.8) or (gain < 0 and ratio > 1.2))


def _signed_volume(window: SignalWindow, days: int) -> float:
    volumes = window.series(window.volume, days)
    changes = window.series(window.daily, days)
    return _ratio(
        sum(volume * ((change > 0) - (change < 0)) for volume, change in zip(volumes, changes, strict=True)),
        sum(volumes),
    )


def _contraction_breakout(window: SignalWindow) -> float:
    narrow = window.volatility(5, 1) < window.volatility(20, 1)
    return float((window.close() > window.prior_high(20)) and narrow)


def _first_limit(window: SignalWindow) -> float:
    limits = window.series(window.limit_up, 20)
    return float(limits[-1] == 1 and sum(limits) == 1)


def _volume_breakout(window: SignalWindow) -> float:
    breakout, expansion = window.close() > window.prior_high(20), window.volume_ratio(5) > 1
    return float(breakout and expansion)


def _amihud(window: SignalWindow) -> float:
    return fmean(
        abs(window.daily(lag) / 100) / max(_positive(window.amount(lag)) / 1_000_000, 1e-9)
        for lag in range(1, 21)
    )


def _daily_formulas() -> tuple[DailyFormula, ...]:
    formulas: list[DailyFormula] = []

    def add(name: str, sessions: int, evaluate: Callable[[SignalWindow], float]) -> None:
        formulas.append(DailyFormula(name, family, sessions, evaluate))

    def period(name: str, sessions: int, horizon: int, evaluate: Callable[[SignalWindow, int], float]) -> None:
        add(name, sessions, lambda window: evaluate(window, horizon))

    def company(field: str) -> None:
        add(field, 1, lambda window: window.company_value(field))

    family = "momentum"
    for days in (1, 2, 3, 5, 10, 20, 40, 60, 120):
        period(f"return_{days}d", days + 1, days, lambda w, n: w.momentum(n))
    for days in (20, 40, 60):
        period(f"qfq_momentum_{days}d_skip5", days + 1, days, lambda w, n: w.momentum(n - 5, 5) / 100)
    for days in (3, 5, 10):
        period(f"acceleration_{days}d", 2 * days + 1, days, lambda w, n: w.momentum(n) - w.momentum(n, n))
    add("momentum_curvature_5d", 16, lambda w: w.momentum(5) - 2 * w.momentum(5, 5) + w.momentum(5, 10))

    family = "trend"
    for days in (5, 10, 20, 60):
        period(f"ma{days}", days + 1, days, lambda w, n: w.mean(n))
    add("ma20_slope_pct", 26, lambda w: _change(w.mean(20), w.mean(20, 6)))
    add("ma_slope", 21, lambda w: Clamp(50 + (w.mean(5) / w.mean(20) - 1) * 1000))
    add("ma20_60_spread_pct", 61, lambda w: _change(w.mean(20), w.mean(60)))
    add("prior_high_20d", 21, lambda w: w.prior_high(20))
    add("breakout_deviation_pct", 21, lambda w: _change(w.close(), w.prior_high(20)))
    add("distance_high_60d_pct", 61, lambda w: _change(w.close(), w.prior_high(60)))
    add("breakout_20d", 21, lambda w: Clamp((w.close() / w.prior_high(20) - 0.9) * 1000))
    add("log_trend_slope_20d", 21, lambda w: _slope(tuple(map(math.log, w.series(w.close, 20, 1)))))
    add("upward_consistency", 22, lambda w: 5 * sum(r > 0 for r in w.series(w.daily, 20, 1)))
    add("trend_efficiency_20d", 21, lambda w: _ratio(w.momentum(20), sum(map(abs, w.series(w.daily, 20)))))

    family = "volume"
    for days in (3, 5, 10, 20):
        period(f"volume_to_{days}d_average", days + 1, days, lambda w, n: w.volume_ratio(n))
    for days in (1, 5, 10):
        period(f"volume_change_{days}d", days + 1, days, lambda w, n: _change(w.volume(), w.volume(n)))
    for days in (5, 20):
        period(f"volume_cv_{days}d", days, days, lambda w, n: _ratio(
            pstdev(w.series(w.volume, n)), fmean(w.series(w.volume, n))
        ))
        period(f"volume_peak_ratio_{days}d", days, days, lambda w, n: _ratio(w.volume(), max(w.series(w.volume, n))))
    add("volume_ma5_to_ma20", 21, lambda w: _ratio(fmean(w.series(w.volume, 5, 1)), fmean(w.series(w.volume, 20, 1))))
    add("volume_expansion_count_5d", 6, lambda w: sum(w.volume(i) > w.volume(i + 1) for i in range(5)))
    add("volume_slope_10d", 11, lambda w: _ratio(_slope(w.series(w.volume, 10, 1)), fmean(w.series(w.volume, 10, 1))))

    family = "price_volume"
    for days in (5, 10, 20):
        period(f"return_volume_corr_{days}d", days + 1, days, lambda w, n: _correlation(
            w.series(w.daily, n), w.series(w.volume, n)
        ))
        period(f"signed_volume_{days}d", days + 1, days, _signed_volume)
    add("price_volume_confirmation", 21, _price_volume_confirmation)
    add("price_volume_divergence", 21, _divergence)
    add("volume_breakout", 21, _volume_breakout)
    add("volume_adjusted_return", 6, lambda w: _ratio(w.daily(), w.volume_ratio(5)))
    add("amplitude_volume_corr_20d", 21, lambda w: _correlation(w.series(w.amplitude, 20), w.series(w.volume, 20)))
    add("price_volume_corr_20d", 20, lambda w: _correlation(w.series(w.close, 20), w.series(w.volume, 20)))

    family = "volatility"
    for days in (5, 10, 20, 60):
        period(f"volatility_{days}d", days + 2, days, lambda w, n: w.volatility(n))
    add("atr20_pct", 22, lambda w: fmean(w.series(w.true_range, 20, 1)))
    add("amplitude_pct", 2, lambda w: w.amplitude())
    add("volatility_compression", 22, lambda w: _ratio(w.volatility(5), w.volatility(20)))
    add("compression_breakout", 22, _contraction_breakout)
    add("max_drawdown_20d", 21, lambda w: _drawdown(w.series(w.close, 20, 1)))
    add("downside_deviation_20d", 22, lambda w: math.sqrt(fmean(min(0, r) ** 2 for r in w.series(w.daily, 20, 1))))
    add("risk_adjusted_return_20d", 22, lambda w: Clamp(50 + _ratio(w.momentum(20), w.volatility(20)) * 5))
    add("return_to_atr_20d", 22, lambda w: _ratio(w.momentum(20), fmean(w.series(w.true_range, 20, 1))))

    family = "candle"
    add("close_location", 1, lambda w: w.location())
    add("upper_shadow_ratio", 1, lambda w: w.shadow(True))
    add("lower_shadow_ratio", 1, lambda w: w.shadow(False))
    add("body_return_pct", 1, lambda w: w.body())
    add("body_ratio", 1, lambda w: _ratio(w.close() - w.opening(), w.high() - w.low()))
    add("log_range", 1, lambda w: math.log(w.high() / w.low()))
    add("body_mean_5d", 5, lambda w: fmean(w.series(w.body, 5)))
    add("close_location_mean_5d", 5, lambda w: fmean(w.series(w.location, 5)))
    add("bullish_streak_20d", 20, lambda w: w.streak(w.body))
    add("bullish_count_5d", 5, lambda w: sum(r > 0 for r in w.series(w.body, 5)))

    family = "strength"
    for days in (5, 10, 20):
        period(f"limit_up_count_{days}d", days, days, lambda w, n: sum(w.series(w.limit_up, n)))
        period(f"strong_count_{days}d", days + 1, days, lambda w, n: sum(r >= 5 for r in w.series(w.daily, n)))
    add("first_limit_up_20d", 20, _first_limit)
    add("limit_up_streak_20d", 20, lambda w: w.streak(w.limit_up))
    add("limit_distance_pct", 1, lambda w: _change(float(w.limit_price()), _positive(w.point().raw_close_price)))
    add("limit_proximity", 1, lambda w: min(1.0, abs(_value(w.row.change_pct)) / _positive(w.row.limit_pct)))
    add("positive_streak_20d", 21, lambda w: w.streak(w.daily))
    add("peak_return_5d", 6, lambda w: max(w.series(w.daily, 5)))
    add("peak_return_20d", 21, lambda w: max(w.series(w.daily, 20)))
    add("short_term_overheat", 21, lambda w: float(
        w.momentum(5) >= 12 or w.momentum(10) >= 20 or _change(w.close(), w.mean(20)) >= 15
    ))

    family = "liquidity"
    add("amount_median_20d", 21, lambda w: median(w.series(w.amount, 20, 1)))
    add("qfq_average_amount_20d", 21, lambda w: fmean(map(_positive, w.series(w.amount, 20, 1))))
    add("amount_to_20d_average", 21, lambda w: w.amount_ratio(20))
    add("amount_to_5d_average", 6, lambda w: w.amount_ratio(5))
    add("turnover_median_20d", 21, lambda w: median(w.series(w.turnover, 20, 1)))
    add("turnover_change_5d", 6, lambda w: w.turnover() - w.turnover(5))
    add("turnover_pct", 1, lambda w: w.turnover())
    add("qfq_amihud_20d", 22, _amihud)

    family = "financial"
    for key in (
        "basic_eps", "book_value_per_share", "revenue_growth_pct", "net_profit_growth_pct", "core_profit_growth_pct",
        "roe_pct", "parent_net_profit", "core_net_profit",
    ):
        company(key)
    add("earnings_yield", 1, lambda w: w.company_value("basic_eps") / _positive(w.point().raw_close_price))
    add("book_to_price", 1, lambda w: w.company_value("book_value_per_share") / _positive(w.point().raw_close_price))

    family = "event"
    for key in (
        "pledge_ratio_pct", "unlock_ratio_pct", "risk_count", "financial_fraud_history",
        "official_investigation_history", "forced_delisting_risk",
    ):
        company(key)
    add("major_shareholder_reduction", 1, lambda w: float(w.company_value("major_shareholder_reduction") > 0))
    add("latest_disclosed_report_loss", 1, lambda w: float(
        min(w.company_value("parent_net_profit"), w.company_value("core_net_profit")) < 0
    ))

    family = "gap"
    add("gap_pct", 2, lambda w: w.gap())
    add("mean_gap_5d", 6, lambda w: fmean(w.series(w.gap, 5)))
    add("gap_up_count_5d", 6, lambda w: sum(r > 0 for r in w.series(w.gap, 5)))
    add("gap_continuation", 2, lambda w: w.gap() * w.body())
    add("overnight_reversal_5d", 6, lambda w: -_correlation(w.series(w.gap, 5), w.series(w.body, 5)))
    add("gap_retention", 2, lambda w: _ratio(w.daily(), abs(w.gap())))
    return tuple(formulas)


DAILY_FORMULAS = _daily_formulas()


__all__ = [
    "DAILY_FORMULAS",
    "DailyFormula",
    "SignalWindow",
]
