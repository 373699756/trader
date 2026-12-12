"""Pure deterministic ranking functions."""

from __future__ import annotations

from collections.abc import Sequence

from trader.recommendation.domain.market.factors import AverageRankPercentiles


def PercentileRanks(values: Sequence[float], *, scale: float = 1.0) -> tuple[float, ...]:
    return AverageRankPercentiles(values, scale=scale)


__all__ = ["PercentileRanks"]
