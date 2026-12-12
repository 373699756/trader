"""Binary calibration errors on observations with known outcomes."""

from dataclasses import dataclass
from statistics import fmean


@dataclass(frozen=True, slots=True)
class ProbabilityErrors:
    brier: float | None
    ece: float | None


def MeasureProbabilityErrors(values: tuple[tuple[float, float], ...]) -> ProbabilityErrors:
    """Use ten equal-width bins, including probability one in the last bin."""
    if not values:
        return ProbabilityErrors(None, None)
    if any(
        type(probability) not in (float, int) or not 0 <= probability <= 1
        or type(target) not in (float, int) or target not in (0.0, 1.0)
        for probability, target in values
    ):
        raise ValueError("probability_observation_invalid")
    error = 0.0
    for bin_index in range(10):
        lower = bin_index / 10.0
        upper = (bin_index + 1) / 10.0
        members = tuple(item for item in values if lower <= item[0] < upper or bin_index == 9 and item[0] == 1.0)
        if members:
            gap = abs(fmean(item[0] for item in members) - fmean(item[1] for item in members))
            error += len(members) / len(values) * gap
    return ProbabilityErrors(fmean((probability - target) ** 2 for probability, target in values), error)
