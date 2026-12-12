"""Research-only closing proxies for local V1 scores; no model probability is a predictor."""

from __future__ import annotations

from dataclasses import dataclass
from math import fsum
from statistics import fmean

from trader.recommendation.domain.market.factors import AverageRankPercentiles, RoundScore
from trader.recommendation.domain.publication.models import Strategy
from trader.training.domain.evaluation.study_factors import ComputeStudyFactors
from trader.training.domain.evaluation.study_inputs import StudySecurity
from trader.training.domain.evaluation.study_schedule import StudyCandidate

LocalWeights = tuple[float, float, float]
_LOCAL = ("return_5d", "return_20d", "close_location", "volatility_20d")


@dataclass(frozen=True, slots=True)
class LocalRanks:
    code: str
    predictors: LocalWeights
    risk: float


def LocalStudyRanks(rows: tuple[StudySecurity, ...]) -> tuple[LocalRanks, ...]:
    values = ComputeStudyFactors(rows, _LOCAL)
    valid = tuple((row, scores) for row, scores in zip(rows, values, strict=True) if None not in scores)
    if not valid:
        return ()
    ranks = tuple(
        AverageRankPercentiles(tuple(float(value) for _, scores in valid if (value := scores[i]) is not None), scale=100)
        for i in range(4)
    )
    return tuple(LocalRanks(row.code, (ranks[0][i], ranks[1][i], ranks[2][i]), ranks[3][i] / 10)
                 for i, (row, _) in enumerate(valid))


def MeasureLocalSpread(
    ranks: tuple[LocalRanks, ...], labels: tuple[tuple[str, bool], ...],
) -> LocalWeights | None:
    """Within-date rank spread between mature positive and negative fitting rows."""
    outcomes = dict(labels)
    positive = tuple(row.predictors for row in ranks if outcomes.get(row.code) is True)
    negative = tuple(row.predictors for row in ranks if outcomes.get(row.code) is False)
    if not positive or not negative:
        return None

    def spread(index: int) -> float:
        return fmean(row[index] for row in positive) - fmean(row[index] for row in negative)

    return spread(0), spread(1), spread(2)


def ConstrainedLocalWeights(history: tuple[LocalWeights, ...]) -> LocalWeights | None:
    """Fit once per rolling split. Keep each coefficient in [0.2, 0.6] with unit sum."""
    if not history:
        return None
    useful = tuple(max(0.0, fmean(day[i] for day in history)) for i in range(3))
    total = fsum(useful)
    if not total:
        return None
    return 0.2 + 0.4 * useful[0] / total, 0.2 + 0.4 * useful[1] / total, 0.2 + 0.4 * useful[2] / total


def LocalStudyScores(
    rows: tuple[StudySecurity, ...], candidate: StudyCandidate, fitted: LocalWeights | None,
) -> tuple[tuple[str, float], ...]:
    if candidate.profile != "v1" or candidate.local_rule == "probability":
        return ()
    weights: LocalWeights = (0.4, 0.2, 0.4) if candidate.target.strategy is Strategy.TOMORROW else (0.25, 0.5, 0.25)
    if candidate.local_rule == "equal":
        weights = (1 / 3, 1 / 3, 1 / 3)
    elif candidate.local_rule == "rolling":
        if fitted is None:
            return ()
        weights = fitted
    elif candidate.local_rule == "no_trend":
        weights = (0, 0, 1)
    elif candidate.local_rule == "no_close_location":
        weights = (weights[0] / sum(weights[:2]), weights[1] / sum(weights[:2]), 0)
    extras = {"with_industry": "industry_strength", "with_financial": "roe_pct"}
    supplement: dict[str, float] = {}
    if candidate.local_rule in extras:
        values = ComputeStudyFactors(rows, (extras[candidate.local_rule],))
        covered = tuple((row.code, item[0]) for row, item in zip(rows, values, strict=True) if item[0] is not None)
        if not covered:
            return ()
        ranked = AverageRankPercentiles(tuple(value for _, value in covered), scale=100)
        supplement = {code: rank for (code, _), rank in zip(covered, ranked, strict=True)}
    result = []
    for row in LocalStudyRanks(rows):
        total = fsum(weight * value for weight, value in zip(weights, row.predictors, strict=True))
        if supplement:
            if row.code not in supplement:
                continue
            total = 0.8 * total + 0.2 * supplement[row.code]
        result.append((row.code, RoundScore(total - (0 if candidate.local_rule == "no_risk" else row.risk))))
    return tuple(result)
