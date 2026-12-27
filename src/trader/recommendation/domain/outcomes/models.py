"""Immutable values for recommendation outcome evaluation and research readers."""

from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal
from enum import Enum
from typing import Literal
from zoneinfo import ZoneInfo

from trader.recommendation.domain.publication.models import Strategy
from trader.recommendation.domain.outcomes.prediction_target import (
    ComparableCloseReturn,
    EvaluatePredictionTarget,
    ParsePredictionTargetIdentity,
)
from trader.recommendation.domain.outcomes.target_outcome import TargetOutcome


def OutcomeHorizons(strategy: Strategy) -> tuple[int, ...]:
    if strategy is Strategy.TOMORROW:
        return (1,)
    if strategy is Strategy.D25:
        return (2, 3, 4, 5)
    raise ValueError("outcome strategy is unsupported")


@dataclass(frozen=True)
class OutcomePrice:
    open_price: float
    high: float
    low: float
    close: float

    def __post_init__(self) -> None:
        prices = (self.open_price, self.high, self.low, self.close)
        if any(not math.isfinite(value) or value <= 0.0 for value in prices):
            raise ValueError("outcome prices must be finite and positive")
        if self.high < max(self.open_price, self.close, self.low) or self.low > min(
            self.open_price,
            self.close,
            self.high,
        ):
            raise ValueError("outcome OHLC prices are inconsistent")


class OutcomeTradingStatus(str, Enum):
    TRADABLE = "tradable"
    SUSPENDED = "suspended"
    ONE_PRICE_LIMIT_DOWN = "one_price_limit_down"
    UNKNOWN = "unknown"


class OutcomeExitStatus(str, Enum):
    TRADABLE = "tradable"
    SUSPENDED = "suspended"
    ONE_PRICE_LIMIT_DOWN = "one_price_limit_down"
    MISSING_CARRIED_FORWARD = "missing_carried_forward"


@dataclass(frozen=True)
class OutcomeBar:
    trade_date: str
    qfq: OutcomePrice
    raw: OutcomePrice
    trading_status: OutcomeTradingStatus
    source: str

    def __post_init__(self) -> None:
        try:
            date.fromisoformat(self.trade_date)
        except ValueError as exc:
            raise ValueError("outcome bar trade date must use ISO format") from exc
        if not isinstance(self.trading_status, OutcomeTradingStatus):
            raise TypeError("outcome bar trading status must be typed")
        if not self.source.strip():
            raise ValueError("outcome bar source is required")


@dataclass(frozen=True)
class BenchmarkReturn:
    trade_date: str
    return_pct: float


@dataclass(frozen=True)
class BenchmarkConstituentReturn:
    stock_code: str
    trade_date: str
    return_pct: float


@dataclass(frozen=True)
class OutcomeTarget:
    snapshot_id: str
    strategy: Strategy
    recommend_date: str
    stock_code: str
    anchor_raw_price: float
    atr20_pct: float | None
    pending_horizons: tuple[int, ...] = ()
    entry_at: datetime | None = None
    prediction_target: str | None = None
    prediction_dates: tuple[date, ...] = ()

    def __post_init__(self) -> None:
        if self.prediction_target is not None:
            target = ParsePredictionTargetIdentity(self.prediction_target)
            if target is None or target.strategy is not self.strategy:
                raise ValueError("outcome target contract is invalid")
        if self.prediction_dates and (
            self.prediction_target is None
            or len(self.prediction_dates) != len(OutcomeHorizons(self.strategy))
            or tuple(sorted(set(self.prediction_dates))) != self.prediction_dates
            or self.prediction_dates[0] <= date.fromisoformat(self.recommend_date)
        ):
            raise ValueError("outcome prediction dates are invalid")
        if self.entry_at is not None:
            if self.entry_at.tzinfo is None or self.entry_at.utcoffset() is None:
                raise ValueError("outcome entry time must be timezone-aware")
            if self.entry_at.astimezone(ZoneInfo("Asia/Shanghai")).date().isoformat() != self.recommend_date:
                raise ValueError("outcome entry time must match the recommendation date")
        supplied = tuple(self.pending_horizons)
        pending = tuple(sorted(set(supplied)))
        if supplied != pending:
            raise ValueError("pending outcome horizons must be sorted and unique")
        if any(horizon not in OutcomeHorizons(self.strategy) for horizon in pending):
            raise ValueError("pending outcome horizons are incompatible with strategy")
        object.__setattr__(self, "pending_horizons", pending)

    def matches_prediction_dates(self, dates: tuple[date, ...]) -> bool:
        """A freeze without a complete window still relies on independently published sessions."""
        return not self.prediction_dates or self.prediction_dates == dates


@dataclass(frozen=True, slots=True)
class TomorrowCloseEvidence:
    code: str
    signal_date: date
    next_date: date
    publication_hash: str
    signal_raw_close: Decimal | None
    signal_close: Decimal | None
    next_close: Decimal | None
    confirmed_suspended: bool
    next_raw_reference: Decimal | None = None
    next_raw_close: Decimal | None = None

    def __post_init__(self) -> None:
        if not self.publication_hash or self.next_date <= self.signal_date:
            raise ValueError("Tomorrow close evidence identity is invalid")


@dataclass(frozen=True, slots=True)
class TomorrowRecommendationOutcome:
    target: OutcomeTarget
    evidence: TomorrowCloseEvidence
    label: TargetOutcome
    settled_at: datetime

    def __post_init__(self) -> None:
        if (
            self.target.strategy is not Strategy.TOMORROW
            or self.target.prediction_target is None
            or self.target.stock_code != self.evidence.code
            or self.target.recommend_date != self.evidence.signal_date.isoformat()
            or not self.target.matches_prediction_dates((self.evidence.next_date,))
            or self.label is TargetOutcome.PENDING
        ):
            raise ValueError("Tomorrow outcome is not terminal or does not match its target")


@dataclass(frozen=True, slots=True)
class D25CloseEvidence:
    code: str
    signal_date: date
    dates: tuple[date, date, date, date]
    publication_hash: str
    signal_raw_close: Decimal
    signal_close: Decimal
    closes: tuple[Decimal, Decimal, Decimal, Decimal]

    def __post_init__(self) -> None:
        if (
            not self.publication_hash or len(self.dates) != 4 or tuple(sorted(set(self.dates))) != self.dates
            or self.dates[0] <= self.signal_date
            or not self.signal_raw_close.is_finite() or self.signal_raw_close <= 0
            or ComparableCloseReturn(self.signal_close, self.closes, sessions=4) is None
        ):
            raise ValueError("D25 close evidence is invalid")


@dataclass(frozen=True, slots=True)
class D25RecommendationOutcome:
    target: OutcomeTarget
    evidence: D25CloseEvidence
    label: TargetOutcome
    settled_at: datetime

    def __post_init__(self) -> None:
        target = ParsePredictionTargetIdentity(self.target.prediction_target)
        if (
            target is None or target.strategy is not Strategy.D25
            or self.target.stock_code != self.evidence.code
            or self.target.recommend_date != self.evidence.signal_date.isoformat()
            or not self.target.matches_prediction_dates(self.evidence.dates)
            or Decimal(str(self.target.anchor_raw_price)) != self.evidence.signal_raw_close
            or self.label is TargetOutcome.PENDING
            or self.label is not EvaluatePredictionTarget(target, self.evidence.signal_close, self.evidence.closes)
        ):
            raise ValueError("D25 outcome is not terminal or does not match its target")

    @property
    def actual_return_pct(self) -> float:
        actual = ComparableCloseReturn(self.evidence.signal_close, self.evidence.closes, sessions=4)
        if actual is None:
            raise ValueError("settled D25 evidence must have comparable prices")
        return float(actual * 100)

    @property
    def period_returns_pct(self) -> tuple[float, float, float, float]:
        """Return each D+2 through D+5 cumulative gain against the same signal close."""
        values = []
        for close in self.evidence.closes:
            gain = ComparableCloseReturn(self.evidence.signal_close, (close,), sessions=1)
            if gain is None:
                raise ValueError("settled D25 evidence must have comparable prices")
            values.append(float(gain * 100))
        d2, d3, d4, d5 = values
        return d2, d3, d4, d5


@dataclass(frozen=True)
class EntryDayPriceWindow:
    """Verified raw-price low from the entry instant through the same day's close."""

    entry_at: datetime
    end_at: datetime
    low_raw_price: float
    source: str

    def __post_init__(self) -> None:
        if any(value.tzinfo is None or value.utcoffset() is None for value in (self.entry_at, self.end_at)):
            raise ValueError("entry-day window times must be timezone-aware")
        entry = self.entry_at.astimezone(ZoneInfo("Asia/Shanghai"))
        end = self.end_at.astimezone(ZoneInfo("Asia/Shanghai"))
        if (
            entry.date() != end.date()
            or entry > end
            or (end.hour, end.minute, end.second, end.microsecond) != (15, 0, 0, 0)
        ):
            raise ValueError("entry-day window must cover entry through the same day's close")
        if not math.isfinite(self.low_raw_price) or self.low_raw_price <= 0 or not self.source.strip():
            raise ValueError("entry-day window requires a positive low and source identity")


@dataclass(frozen=True)
class RecommendationOutcome:
    snapshot_id: str
    strategy: Strategy
    recommend_date: str
    stock_code: str
    horizon: int
    status: Literal["complete", "benchmark_missing", "insufficient_data"]
    settled_at: datetime
    anchor_raw_price: float
    anchor_qfq_price: float | None
    atr20_pct: float | None
    minimum_qfq_low: float | None = None
    end_qfq_close: float | None = None
    exit_status: OutcomeExitStatus | None = None
    untradable_dates: tuple[str, ...] = ()
    gross_return_pct: float | None = None
    benchmark_return_pct: float | None = None
    net_excess_return_pct: float | None = None
    mae_pct: float | None = None
    mae_atr: float | None = None
    severe_drawdown: bool | None = None
    quality_reason: str = ""

    def __post_init__(self) -> None:
        if self.horizon not in OutcomeHorizons(self.strategy):
            raise ValueError("recommendation outcome horizon is incompatible with strategy")
        if self.status not in {"complete", "benchmark_missing", "insufficient_data"}:
            raise ValueError("recommendation outcome status is invalid")
        if self.exit_status is not None and not isinstance(self.exit_status, OutcomeExitStatus):
            raise TypeError("recommendation outcome exit status must be typed")
        if tuple(sorted(set(self.untradable_dates))) != self.untradable_dates:
            raise ValueError("untradable outcome dates must be sorted and unique")
        for trade_date in self.untradable_dates:
            try:
                date.fromisoformat(trade_date)
            except ValueError as exc:
                raise ValueError("untradable outcome dates must use ISO format") from exc
        if self.status != "insufficient_data":
            required = (
                self.anchor_raw_price,
                self.anchor_qfq_price,
                self.minimum_qfq_low,
                self.end_qfq_close,
                self.gross_return_pct,
                self.mae_pct,
            )
            if self.exit_status is None or any(value is None or not math.isfinite(value) for value in required):
                raise ValueError("settled recommendation outcome is incomplete")
        if self.status == "complete" and (self.benchmark_return_pct is None or self.net_excess_return_pct is None):
            raise ValueError("complete recommendation outcome requires benchmark and net excess return")
        if self.atr20_pct is not None and (not math.isfinite(self.atr20_pct) or self.atr20_pct <= 0.0):
            raise ValueError("recommendation outcome ATR20 must be positive when available")
        if self.mae_atr is not None and not math.isfinite(self.mae_atr):
            raise ValueError("recommendation outcome MAE/ATR must be finite when available")

    @property
    def exit_untradable(self) -> bool | None:
        if self.exit_status is None:
            return None
        return self.exit_status is not OutcomeExitStatus.TRADABLE

    @property
    def is_retryable(self) -> bool:
        """Whether later source evidence can complete this horizon without changing its identity."""

        return self.status == "benchmark_missing" or (
            self.status == "insufficient_data"
            and self.quality_reason in {"horizon_not_due", "tradability_unknown", "invalid_reference_bar"}
        )

    @property
    def risk_label_complete(self) -> bool:
        return self.atr20_pct is not None and self.mae_atr is not None and self.severe_drawdown is not None


__all__ = [
    "BenchmarkConstituentReturn",
    "BenchmarkReturn",
    "D25CloseEvidence",
    "D25RecommendationOutcome",
    "OutcomeBar",
    "OutcomeExitStatus",
    "OutcomePrice",
    "OutcomeTarget",
    "OutcomeTradingStatus",
    "RecommendationOutcome",
    "OutcomeHorizons",
]
