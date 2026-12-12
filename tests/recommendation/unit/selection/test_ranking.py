from __future__ import annotations

import pytest

from trader.recommendation.domain.publication.models import Strategy
from trader.recommendation.domain.selection.ranking import MinimumSelectionScore


@pytest.mark.parametrize("strategy, threshold", ((Strategy.TOMORROW, 78.0), (Strategy.D25, 76.0)))
@pytest.mark.parametrize("phase", ("morning_main", "midday", "afternoon", "before_close", "final_quote", "close_fallback"))
def test_selection_uses_the_strategy_observation_floor(strategy: Strategy, threshold: float, phase: str) -> None:
    thresholds = {"tomorrow": 78.0, "d25": 76.0}
    assert MinimumSelectionScore(strategy, thresholds, phase=phase, observation_margin=5.0) == threshold - 5.0


def test_selection_requires_an_execution_window_and_a_configured_threshold() -> None:
    thresholds = {"tomorrow": 78.0}
    assert MinimumSelectionScore(Strategy.TOMORROW, thresholds, phase="after_close", observation_margin=5.0) is None
    assert MinimumSelectionScore(Strategy.D25, thresholds, phase="afternoon", observation_margin=5.0) is None
    assert MinimumSelectionScore(Strategy.LONG, thresholds, phase="afternoon", observation_margin=5.0) == 0.0
