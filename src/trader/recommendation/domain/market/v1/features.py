"""Pure completed-session V1 features shared by fitting and inference."""

from __future__ import annotations

import math
from collections import deque
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date

LEARNED_RANK_HISTORY_SESSIONS = 251
LEARNED_RANK_FEATURE_IDS = (
    "completed_return_1d",
    "completed_return_3d",
    "completed_return_5d",
    "completed_return_20d",
    "completed_return_60d",
    "completed_return_120d",
    "completed_return_250d",
    "completed_volatility_20d",
    "completed_drawdown_60d",
    "completed_log_average_amount_20d",
)


@dataclass(frozen=True, slots=True)
class LearnedRankDailyPoint:
    trade_date: date
    close_price: float
    amount: float

    def __post_init__(self) -> None:
        if (
            type(self.trade_date) is not date
            or not math.isfinite(self.close_price)
            or self.close_price <= 0.0
            or not math.isfinite(self.amount)
            or self.amount < 0.0
        ):
            raise ValueError("learned-rank daily point requires positive price and nonnegative amount")


def CalculateLearnedRankFeatures(points: Sequence[LearnedRankDailyPoint]) -> tuple[float, ...] | None:
    """Use exactly 251 complete, ascending sessions ending before the freeze day.

    The caller verifies membership and continuity against its market calendar;
    this calculator never skips an invalid session or substitutes a live quote.
    """

    if len(points) != LEARNED_RANK_HISTORY_SESSIONS:
        return None
    if any(left.trade_date >= right.trade_date for left, right in zip(points, points[1:], strict=False)):
        return None
    daily = tuple(_daily_return(points[index - 1], points[index]) for index in range(231, 251))
    return _calculate(points, daily, max(point.close_price for point in points[-60:]))


class LearnedRankWindow:
    """Keep validated consecutive points, daily returns and the 60-session high."""

    def __init__(self) -> None:
        self._points: deque[LearnedRankDailyPoint] = deque(maxlen=LEARNED_RANK_HISTORY_SESSIONS)
        self._daily: deque[float] = deque(maxlen=20)
        self._highs: deque[LearnedRankDailyPoint] = deque()

    def clear(self) -> None:
        self._points.clear()
        self._daily.clear()
        self._highs.clear()

    def append(self, point: LearnedRankDailyPoint) -> None:
        points = self._points
        if points:
            if points[-1].trade_date >= point.trade_date:
                raise ValueError("learned-rank history must be strictly ascending")
            self._daily.append(_daily_return(points[-1], point))
        if len(points) >= 60 and self._highs[0] is points[-60]:
            self._highs.popleft()
        while self._highs and self._highs[-1].close_price < point.close_price:
            self._highs.pop()
        self._highs.append(point)
        points.append(point)

    def features(self) -> tuple[float, ...] | None:
        if len(self._points) != LEARNED_RANK_HISTORY_SESSIONS:
            return None
        return _calculate(self._points, self._daily, self._highs[0].close_price)


def _daily_return(previous: LearnedRankDailyPoint, current: LearnedRankDailyPoint) -> float:
    return current.close_price / previous.close_price - 1.0


def _calculate(
    points: Sequence[LearnedRankDailyPoint], daily: Sequence[float], high: float,
) -> tuple[float, ...] | None:
    close = points[-1].close_price
    returns = tuple(close / points[-horizon - 1].close_price - 1.0 for horizon in (1, 3, 5, 20, 60, 120, 250))
    mean = math.fsum(daily) / len(daily)
    volatility = math.sqrt(math.fsum((value - mean) ** 2 for value in daily) / len(daily))
    drawdown = close / high - 1.0
    average_amount = math.fsum(points[index].amount for index in range(-20, 0)) / 20.0
    if average_amount <= 0.0:
        return None
    log_amount = math.log(average_amount)
    result = (*returns, volatility, drawdown, log_amount)
    return result if all(math.isfinite(value) for value in result) else None


__all__ = [
    "CalculateLearnedRankFeatures",
    "LEARNED_RANK_FEATURE_IDS",
    "LEARNED_RANK_HISTORY_SESSIONS",
    "LearnedRankDailyPoint",
    "LearnedRankWindow",
]
