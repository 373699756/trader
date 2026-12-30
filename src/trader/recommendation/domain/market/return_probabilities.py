"""Probabilities in model class order: loss, non-negative below target, target reached."""

import math
from dataclasses import dataclass


def ValidReturnProbabilities(downside: float | None, neutral: float | None, target: float | None) -> bool:
    if downside is None or neutral is None or target is None:
        return False
    values = (downside, neutral, target)
    return all(
        isinstance(p, (int, float)) and not isinstance(p, bool) and 0.0 <= p <= 1.0 for p in values
    ) and math.isclose(math.fsum(values), 1.0, abs_tol=1e-6)


@dataclass(frozen=True, slots=True)
class ReturnProbabilities:
    downside_probability: float
    neutral_probability: float
    target_probability: float

    def __post_init__(self) -> None:
        if not ValidReturnProbabilities(self.downside_probability, self.neutral_probability, self.target_probability):
            raise ValueError("invalid_return_probabilities")
