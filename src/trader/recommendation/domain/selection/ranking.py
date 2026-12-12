"""Shared preselection features and local observation thresholds."""

from __future__ import annotations

from collections.abc import Mapping

from trader.recommendation.domain.publication.models import Strategy

CORE_FIELDS = (
    "amount_percentile_20d",
    "relative_strength_5d",
    "relative_strength_20d",
    "ma20_60_position",
    "volatility_20d",
    "max_drawdown_20d",
)

_EXECUTION_PHASES = frozenset(
    {
        "before_close",
        "morning_observe",
        "morning_main",
        "morning_late",
        "midday",
        "afternoon",
        "final_review",
        "final_quote",
        "close_fallback",
    }
)


def MinimumSelectionScore(
    strategy: Strategy,
    thresholds: Mapping[str, float],
    *,
    phase: str,
    observation_margin: float,
) -> float | None:
    if observation_margin < 0.0:
        raise ValueError("observation_margin cannot be negative")
    if strategy is Strategy.LONG:
        return 0.0
    if phase not in _EXECUTION_PHASES:
        return None
    threshold = thresholds.get(strategy.value)
    if threshold is None:
        return None
    return max(0.0, threshold - observation_margin)


__all__ = ["CORE_FIELDS", "MinimumSelectionScore"]
