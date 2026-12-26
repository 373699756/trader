"""A single pre-heat market interaction for the Tomorrow V5 development comparison."""

from dataclasses import replace
from math import isfinite

import numpy as np
from numpy.typing import NDArray

from trader.recommendation.domain.market.tomorrow_probability import TOMORROW_FEATURE_NAMES
from trader.recommendation.domain.publication.models import Strategy
from trader.training.domain.evaluation.study_factors import ComputeStudyFactors
from trader.training.domain.evaluation.study_inputs import StudyDay
from trader.training.infra.research.study_algorithms import StudyAlgorithmUnavailableError, StudyMatrix


def BreadthInteraction(day: StudyDay, codes: tuple[str, ...]) -> tuple[float, ...]:
    """Multiply the fraction advancing by each requested stock's raw open-to-close return in percent."""
    if not codes:
        return ()
    population = day.population(Strategy.TOMORROW)
    current = {row.code: row.history[-1] for row in population}
    requested = set(codes)
    if len(requested) != len(codes) or not requested.issubset(current):
        raise StudyAlgorithmUnavailableError("breadth_population_mismatch")
    # This market factor uses every known eligible change and broadcasts the same result to all positions.
    breadth_pct = ComputeStudyFactors(population, ("market_breadth",), positions=(0,))[0][0]
    if breadth_pct is None or not 0 <= breadth_pct <= 100:
        raise StudyAlgorithmUnavailableError("breadth_market_unavailable")
    fraction = breadth_pct / 100.0
    values = []
    for code in codes:
        point = current[code]
        if point is None or not point.raw_open or not point.raw_close_price:
            raise StudyAlgorithmUnavailableError("breadth_raw_bar_unavailable")
        value = fraction * ((point.raw_close_price / point.raw_open - 1) * 100)
        if not isfinite(value):
            raise StudyAlgorithmUnavailableError("breadth_interaction_invalid")
        values.append(value)
    return tuple(values)


def AddBreadthColumn(part: StudyMatrix, values: NDArray[np.float32]) -> StudyMatrix:
    """Append one auxiliary input without copying or reindexing the 60-session windows."""
    if part.sequences is None or part.features.shape[1] != len(TOMORROW_FEATURE_NAMES) or part.factor_names:
        raise StudyAlgorithmUnavailableError("breadth_layout_invalid")
    if values.shape != (len(part.features),) or values.dtype != np.float32 or not np.isfinite(values).all():
        raise StudyAlgorithmUnavailableError("breadth_column_invalid")
    features = np.column_stack((part.features, values))
    features.flags.writeable = False
    return replace(part, features=features, factor_names=("breadth_open_return_pct",))


__all__ = ["AddBreadthColumn", "BreadthInteraction"]
