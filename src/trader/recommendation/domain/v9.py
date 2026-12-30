"""Cross-sectional selection for the local price and volume research board."""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass
from datetime import date, datetime

from trader.recommendation.domain.market.factors import AverageRankPercentiles
from trader.recommendation.domain.publication.models import Strategy

_WEIGHTS = (8, 7, 5)


def V9WeightedRank(expected: float, rank: float, safety: float) -> float:
    return sum(weight * value for weight, value in zip(_WEIGHTS, (expected, rank, safety), strict=True))


def V9Score(weighted_rank: float, scale: int) -> float:
    return weighted_rank * 100 / (scale * sum(_WEIGHTS))


@dataclass(frozen=True, slots=True)
class V9Candidate:
    code: str
    name: str
    board: str
    industry: str
    price: float
    amount: float
    quote_source_time: datetime
    disposition: str
    execution_gate: str | None
    predicted_return: float
    rank_score: float
    risk_probability: float


@dataclass(frozen=True, slots=True)
class V9Seat:
    candidate: V9Candidate
    rank: int
    score: float
    return_percentile: float
    rank_percentile: float
    safety_percentile: float

    @property
    def code(self) -> str:
        return self.candidate.code

    @property
    def quote_source_time(self) -> datetime:
        return self.candidate.quote_source_time


@dataclass(frozen=True, slots=True)
class V9Ranking:
    strategy: Strategy
    trade_date: date
    target_identity: str
    observed_at: datetime
    generated_at: datetime
    trained_at: datetime
    source_cutoff: date
    model_hash: str
    source_hash: str
    population_count: int
    common_count: int
    seats: tuple[V9Seat, ...]


def RankV9Candidates(candidates: tuple[V9Candidate, ...]) -> tuple[V9Seat, ...]:
    """Rank all three signals on one pool. Resolve exact ties before rounding for display."""
    if not candidates:
        raise ValueError("v9_input_unavailable")
    if len({row.code for row in candidates}) != len(candidates) or any(
        not 0 <= row.risk_probability <= 1 for row in candidates
    ):
        raise ValueError("v9_invalid_predictions")
    scale = 2 * max(1, len(candidates) - 1)
    returns = AverageRankPercentiles([row.predicted_return for row in candidates], scale=scale)
    ranks = AverageRankPercentiles([row.rank_score for row in candidates], scale=scale)
    safety = AverageRankPercentiles([-row.risk_probability for row in candidates], scale=scale)
    weighted = tuple(V9WeightedRank(*row) for row in zip(returns, ranks, safety, strict=True))
    indices = sorted(range(len(candidates)), key=lambda i: (-weighted[i], candidates[i].code))
    seats: list[V9Seat] = []
    boards: Counter[str] = Counter()
    for i in indices:
        row = candidates[i]
        if boards[row.board] >= 4:
            continue
        seats.append(V9Seat(
            row, len(seats) + 1, V9Score(weighted[i], scale),
            returns[i] * 100 / scale, ranks[i] * 100 / scale, safety[i] * 100 / scale,
        ))
        boards[row.board] += 1
        if len(seats) == 6:
            break
    return tuple(seats)
