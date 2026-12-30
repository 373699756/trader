"""Rank the selected V6 signals on one common population."""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass, field
from datetime import date, datetime
from enum import Enum
from fractions import Fraction
from math import lcm

from trader.recommendation.domain.market.factors import AverageRankPercentiles
from trader.recommendation.domain.market.return_probabilities import ReturnProbabilities, ValidReturnProbabilities
from trader.recommendation.domain.publication.models import ScoredDisposition, Strategy
from trader.recommendation.domain.scoring.profile_identity import ScoringProfileId

V6_BASE_PROFILES: tuple[ScoringProfileId, ...] = ("v1", "v2", "v3")


class V6SourceError(ValueError):
    """A ranking cannot be proved from this set of observations."""


def CountDownsideVotes(probabilities: tuple[float, ...]) -> int:
    if len(probabilities) != len(V6_BASE_PROFILES):
        raise V6SourceError("v6_missing_return_probabilities")
    return sum(value > 0.5 for value in probabilities)


@dataclass(frozen=True, slots=True)
class V6Weights:
    local: float
    logistic: float
    lightgbm: float
    lambdarank: float
    tcn: float

    def __post_init__(self) -> None:
        if any(isinstance(value, bool) or not 0 <= value <= 1 for value in self._values()):
            raise ValueError("v6_weights_invalid")
        if sum(self._fractions()) != 1:
            raise ValueError("v6_weights_invalid")

    @property
    def profiles(self) -> tuple[ScoringProfileId, ...]:
        return (*V6_BASE_PROFILES, "v5") if self.tcn > 0 else V6_BASE_PROFILES

    def _values(self) -> tuple[float, ...]:
        return self.local, self.logistic, self.lightgbm, self.lambdarank, self.tcn

    def _fractions(self) -> tuple[Fraction, ...]:
        return tuple(Fraction(str(value)) for value in self._values())

    def coefficients(self) -> tuple[int, ...]:
        """Keep exact decimal weights through the code tie-breaker."""
        fractions = self._fractions()
        denominator = lcm(*(value.denominator for value in fractions))
        return tuple(int(value * denominator) for value in fractions)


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
    v5_probability: float | None = field(default=None, kw_only=True)
    voter_downside: tuple[float, ...] = field(default=(), kw_only=True)
    voter_neutral: tuple[float, ...] = field(default=(), kw_only=True)

    def __post_init__(self) -> None:
        if not self.voter_downside and not self.voter_neutral:
            return  # A historical seat may have no vote evidence.
        if (
            len(self.voter_downside) != 3 or len(self.voter_neutral) != 3
            or not all(ValidReturnProbabilities(*values) for values in self._probabilities())
        ):
            raise V6SourceError("v6_invalid_return_probabilities")

    def _probabilities(self) -> tuple[tuple[float, float, float], ...]:
        targets = (self.v1_probability, self.v2_probability, self.v3_probability)
        return tuple(zip(self.voter_downside, self.voter_neutral, targets, strict=True))

    @property
    def voters(self) -> tuple[ReturnProbabilities, ...]:
        return tuple(ReturnProbabilities(*values) for values in self._probabilities()) if self.voter_downside else ()

    @property
    def downside_votes(self) -> int:
        return CountDownsideVotes(self.voter_downside)


@dataclass(frozen=True, slots=True)
class V6Seat(V6Candidate):
    rank: int
    score: float
    local_percentile: float
    v1_percentile: float
    v2_percentile: float
    v3_percentile: float
    v5_percentile: float | None = field(default=None, kw_only=True)


@dataclass(frozen=True, slots=True)
class V6Ranking:
    strategy: Strategy
    trade_date: date
    observed_at: datetime
    population_count: int
    common_count: int
    source_counts: tuple[int, ...]
    source_versions: tuple[str, ...]
    seats: tuple[V6Seat, ...]
    weights: V6Weights | None
    veto_count: int | None = None
    percentile_count: int | None = None
    generated_at: datetime | None = None


class V6Selection(Enum):
    FIXED = "fixed"
    ORIGINAL = "original"
    CONTINUOUS = "continuous"
    INDUSTRY_LIMITED = "industry_limited"


@dataclass(frozen=True, slots=True)
class V6Comparison:
    """Read-only counterfactuals computed from exactly one common population."""

    original: V6Ranking
    fixed: V6Ranking
    continuous: V6Ranking
    industry_limited: V6Ranking


def WeightedRank(coefficients: tuple[int, ...], ranks: tuple[int, ...]) -> int:
    """Use twice the zero-based mean ranks, with zero in the unused V5 slot."""
    return sum(weight * rank for weight, rank in zip(coefficients, ranks, strict=True))


def RankV6Candidates(
    candidates: tuple[V6Candidate, ...],
    *,
    strategy: Strategy,
    trade_date: date,
    observed_at: datetime,
    population_count: int,
    source_counts: tuple[int, ...],
    source_versions: tuple[str, ...],
    weights: V6Weights,
    selection: V6Selection = V6Selection.FIXED,
) -> V6Ranking:
    """Rank without rounding intermediate percentiles or reinterpreting scores as probabilities."""
    if strategy not in (Strategy.TOMORROW, Strategy.D25):
        raise V6SourceError("v6_invalid_strategy")
    if not candidates:
        raise V6SourceError("v6_empty_common_population")
    if (
        len(source_counts) != len(weights.profiles) or len(source_versions) != len(weights.profiles)
        or len({item.code for item in candidates}) != len(candidates)
        or min(source_counts) < len(candidates)
        or max(source_counts) > population_count
        or any(item.disposition == ScoredDisposition.REJECT.value for item in candidates)
    ):
        raise V6SourceError("v6_invalid_common_population")
    v5_values = tuple(item.v5_probability for item in candidates if item.v5_probability is not None)
    if len(v5_values) != (len(candidates) if weights.tcn > 0 else 0) or any(not 0 <= p <= 1 for p in v5_values):
        raise V6SourceError("v6_invalid_v5_probability")
    common = len(candidates)
    vetoed: frozenset[str] = frozenset()
    if selection is V6Selection.ORIGINAL:
        vetoed = frozenset(item.code for item in candidates if item.downside_votes >= 2)
        candidates = tuple(item for item in candidates if item.code not in vetoed)
        v5_values = tuple(item.v5_probability for item in candidates if item.v5_probability is not None)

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
    tcn = AverageRankPercentiles(v5_values, scale=scale)
    coefficients = weights.coefficients()
    numerator = tuple(
        WeightedRank(coefficients, (
            int(local[i]), int(logistic[i]), int(lightgbm[i]), int(lambdarank[i]), int(tcn[i]) if tcn else 0,
        ))
        for i in range(len(candidates))
    )
    denominator = scale * sum(coefficients)
    if selection in (V6Selection.FIXED, V6Selection.INDUSTRY_LIMITED):
        vetoed = frozenset(item.code for item in candidates if item.downside_votes >= 2)
    elif selection is V6Selection.CONTINUOUS and any(not item.voters for item in candidates):
        raise V6SourceError("v6_missing_return_probabilities")
    # Only the offline continuous comparison deducts 20 points times the mean
    # loss probability of V1 and V2. Keep exact decimal ties until code ordering.
    adjusted = (
        tuple(
            Fraction(value * 100, denominator)
            - 10 * (Fraction(str(item.voter_downside[0])) + Fraction(str(item.voter_downside[1])))
            for item, value in zip(candidates, numerator, strict=True)
        )
        if selection is V6Selection.CONTINUOUS
        else ()
    )
    order = adjusted or numerator
    by_board: Counter[str] = Counter()
    by_industry: Counter[str] = Counter()
    seats: list[V6Seat] = []
    for index in sorted(range(len(candidates)), key=lambda i: (-order[i], candidates[i].code)):
        candidate = candidates[index]
        if candidate.code in vetoed or by_board[candidate.board] >= 4:
            continue
        if selection is V6Selection.INDUSTRY_LIMITED and by_industry[candidate.industry] >= 2:
            continue
        by_board[candidate.board] += 1
        by_industry[candidate.industry] += 1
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
            v5_probability=candidate.v5_probability,
            voter_downside=candidate.voter_downside,
            voter_neutral=candidate.voter_neutral,
            disposition=candidate.disposition,
            execution_gate=candidate.execution_gate,
            rank=len(seats) + 1,
            score=float(adjusted[index]) if adjusted else numerator[index] * 100 / denominator,
            local_percentile=local[index] * 100 / scale,
            v1_percentile=logistic[index] * 100 / scale,
            v2_percentile=lightgbm[index] * 100 / scale,
            v3_percentile=lambdarank[index] * 100 / scale,
            v5_percentile=tcn[index] * 100 / scale if tcn else None,
        ))
        if len(seats) == 6:
            break
    return V6Ranking(
        strategy, trade_date, observed_at, population_count, common, source_counts, source_versions,
        tuple(seats), weights, veto_count=len(vetoed), percentile_count=len(candidates),
    )


__all__ = [
    "V6_BASE_PROFILES", "RankV6Candidates", "V6Candidate", "V6Ranking", "V6Seat", "V6SourceError",
    "V6Weights", "WeightedRank", "CountDownsideVotes", "V6Comparison", "V6Selection",
]
