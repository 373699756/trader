"""V6 ranks four signals on one intersection of three scored populations."""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass
from datetime import date, datetime

from trader.recommendation.domain.market.factors import AverageRankPercentiles
from trader.recommendation.domain.publication.models import ScoredDisposition, Strategy


class V6SourceError(ValueError):
    """A ranking cannot be proved from this set of observations."""


@dataclass(frozen=True, slots=True)
class V6Candidate:
    code: str
    board: str
    industry: str
    price: float
    amount: float
    quote_source_time: datetime
    local_score: float
    v1_probability: float
    v2_probability: float
    v3_probability: float
    v3_ranking_score: float
    disposition: str
    execution_gate: str | None


@dataclass(frozen=True, slots=True)
class V6Seat(V6Candidate):
    rank: int
    score: float
    local_percentile: float
    v1_percentile: float
    v2_percentile: float
    v3_percentile: float


@dataclass(frozen=True, slots=True)
class V6Ranking:
    strategy: Strategy
    trade_date: date
    observed_at: datetime
    population_count: int
    common_count: int
    source_counts: tuple[int, int, int]
    source_versions: tuple[str, str, str]
    seats: tuple[V6Seat, ...]


def RankV6Candidates(
    candidates: tuple[V6Candidate, ...],
    *,
    strategy: Strategy,
    trade_date: date,
    observed_at: datetime,
    population_count: int,
    source_counts: tuple[int, int, int],
    source_versions: tuple[str, str, str],
) -> V6Ranking:
    """Rank without rounding intermediate percentiles or reinterpreting scores as probabilities."""
    if strategy not in (Strategy.TOMORROW, Strategy.D25):
        raise V6SourceError("v6_invalid_strategy")
    if not candidates:
        raise V6SourceError("v6_empty_common_population")
    if (
        len({item.code for item in candidates}) != len(candidates)
        or min(source_counts) < len(candidates)
        or max(source_counts) > population_count
        or any(item.disposition == ScoredDisposition.REJECT.value for item in candidates)
    ):
        raise V6SourceError("v6_invalid_common_population")

    # Twice the zero-based average rank is integral even for tied blocks. This
    # preserves exact ties in the weighted sum through the code tie-breaker.
    scale = 2 * max(1, len(candidates) - 1)
    local = AverageRankPercentiles([item.local_score for item in candidates], scale=scale)
    logistic = AverageRankPercentiles([item.v1_probability for item in candidates], scale=scale)
    lightgbm = AverageRankPercentiles([item.v2_probability for item in candidates], scale=scale)
    tomorrow = strategy is Strategy.TOMORROW
    lambdarank = AverageRankPercentiles(
        [item.v3_probability if tomorrow else item.v3_ranking_score for item in candidates], scale=scale,
    )
    numerator = tuple(
        a + b + (2 * c + 4 * d if tomorrow else c + d)
        for a, b, c, d in zip(local, logistic, lightgbm, lambdarank, strict=True)
    )
    denominator = scale * (8 if tomorrow else 4)
    by_board: Counter[str] = Counter()
    seats: list[V6Seat] = []
    for index in sorted(range(len(candidates)), key=lambda i: (-numerator[i], candidates[i].code)):
        candidate = candidates[index]
        if by_board[candidate.board] >= 4:
            continue
        by_board[candidate.board] += 1
        seats.append(V6Seat(
            code=candidate.code,
            board=candidate.board,
            industry=candidate.industry,
            price=candidate.price,
            amount=candidate.amount,
            quote_source_time=candidate.quote_source_time,
            local_score=candidate.local_score,
            v1_probability=candidate.v1_probability,
            v2_probability=candidate.v2_probability,
            v3_probability=candidate.v3_probability,
            v3_ranking_score=candidate.v3_ranking_score,
            disposition=candidate.disposition,
            execution_gate=candidate.execution_gate,
            rank=len(seats) + 1,
            score=numerator[index] * 100 / denominator,
            local_percentile=local[index] * 100 / scale,
            v1_percentile=logistic[index] * 100 / scale,
            v2_percentile=lightgbm[index] * 100 / scale,
            v3_percentile=lambdarank[index] * 100 / scale,
        ))
        if len(seats) == 6:
            break
    return V6Ranking(
        strategy, trade_date, observed_at, population_count, len(candidates), source_counts, source_versions, tuple(seats),
    )


__all__ = ["RankV6Candidates", "V6Candidate", "V6Ranking", "V6Seat", "V6SourceError"]
