"""Pure board-relative recommendation scoring."""

from __future__ import annotations

import hashlib
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from decimal import Decimal
from functools import lru_cache
from types import MappingProxyType
from typing import Literal

from trader.recommendation.domain.candidate.composition import Compose, LocalScoreResult
from trader.recommendation.domain.evidence.missing_value_policy import (
    AssessMissingValues,
    MissingFieldRule,
    MissingValuePolicy,
)
from trader.recommendation.domain.evidence.quality import MissingSeverity
from trader.recommendation.domain.market.factors import Clamp, WeightedScore
from trader.recommendation.domain.market.models import (
    Board,
    BoardPopulation,
    CrossSectionStats,
    FeatureSnapshot,
)
from trader.recommendation.domain.publication.models import (
    BoardStrategyPolicy,
    Strategy,
)
from trader.recommendation.domain.scoring.company import VisibleD25FinancialScores
from trader.recommendation.domain.scoring.scoring_calculations import (
    MAX_FALLBACK_SESSIONS,
    MIN_BOARD_SAMPLE,
    SupportedWeight,
    CalculateBaseReliability,
    BuildDefaultCompetitionGroup,
    BuildScoringDistributions,
    ClassifyLiquidityBucket,
    NormalizeScoringFeatures,
    BuildPopulationVersion,
    PopulationVersionIdentity,
    CalculateScoringQuantile,
    IsValueMissing,
)



@dataclass(frozen=True)
class BoardCrossSection:
    """Immutable board population and enriched feature values.

    ``reference_values`` is retained only for the bounded cache and contains
    primitive tuples, never mutable snapshots or external client objects.
    """

    board: Board
    merge_epoch: str
    trade_date: str
    phase: str
    data_version: str
    population: BoardPopulation
    features: tuple[FeatureSnapshot, ...]
    reference_values: Mapping[str, tuple[float, ...]]
    normalization: Mapping[str, CrossSectionStats]

    def __post_init__(self) -> None:
        object.__setattr__(self, "features", tuple(self.features))
        object.__setattr__(
            self,
            "reference_values",
            MappingProxyType({name: tuple(values) for name, values in self.reference_values.items()}),
        )
        object.__setattr__(self, "normalization", MappingProxyType(dict(self.normalization)))


@dataclass(frozen=True)
class BoardCrossSectionRequest:
    features: Sequence[FeatureSnapshot]
    board: Board
    merge_epoch: str
    trade_date: str
    phase: str
    data_version: str
    fallback: BoardCrossSection | None = None
    fallback_age_sessions: int | None = None
    competition_groups: Mapping[str, tuple[str, str, str]] | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "features", tuple(self.features))
        groups = None if self.competition_groups is None else MappingProxyType(dict(self.competition_groups))
        object.__setattr__(self, "competition_groups", groups)


@dataclass(frozen=True)
class _PopulationBasis:
    status: Literal["current", "fallback", "stale", "insufficient"]
    reference_values: Mapping[str, Sequence[float]]
    population_source: Mapping[str, Sequence[float]]
    fallback_date: str | None
    fallback_age: int | None


def BuildBoardCrossSection(
    request: BoardCrossSectionRequest,
    *,
    include_population_features: bool = True,
) -> BoardCrossSection:
    """Build complete board statistics, optionally retaining enriched population rows."""

    _validate_request(request)
    ordered = _ordered_board_features(request.features, request.board)
    current_distributions = BuildScoringDistributions(ordered)
    current_sample = sum(
        item.optional_value("amount_median_20d") is not None and item.value("amount_median_20d") > 0.0
        for item in ordered
    )
    basis = _population_basis(request, current_distributions, current_sample)
    population = _build_population(request, basis, current_sample, len(ordered))
    enriched, normalization = (
        _project_board_features(ordered, population, basis.reference_values, request)
        if include_population_features else ((), {})
    )
    return BoardCrossSection(
        board=request.board,
        merge_epoch=request.merge_epoch,
        trade_date=request.trade_date,
        phase=request.phase,
        data_version=request.data_version,

        population=population,
        features=enriched,
        reference_values={name: tuple(values) for name, values in basis.reference_values.items()},
        normalization=normalization,
    )


def _ordered_board_features(features: Sequence[FeatureSnapshot], board: Board) -> tuple[FeatureSnapshot, ...]:
    return tuple(sorted((item for item in features if item.quote.board is board), key=lambda item: item.quote.code))


def _validate_request(request: BoardCrossSectionRequest) -> None:
    if request.board is Board.UNSUPPORTED:
        raise ValueError("unsupported board cannot be scored")
    identity = (request.merge_epoch, request.trade_date, request.phase, request.data_version)
    if not all(identity):
        raise ValueError("board cross-section identity must not be empty")


def _population_basis(
    request: BoardCrossSectionRequest,
    current_distributions: Mapping[str, Sequence[float]],
    current_sample: int,
) -> _PopulationBasis:
    fallback = request.fallback
    fallback_age = request.fallback_age_sessions
    fallback_ok = (
        fallback is not None
        and fallback.board is request.board
        and fallback.phase == request.phase
        and fallback.population.status == "current"
        and fallback.population.sample_size >= MIN_BOARD_SAMPLE
        and fallback_age is not None
        and 0 <= fallback_age <= MAX_FALLBACK_SESSIONS
        and fallback.population.trade_date < request.trade_date
    )
    if current_sample >= MIN_BOARD_SAMPLE:
        return _PopulationBasis("current", current_distributions, current_distributions, None, None)
    if fallback_ok and fallback is not None:
        return _PopulationBasis(
            "fallback",
            fallback.reference_values,
            fallback.reference_values,
            fallback.population.trade_date,
            fallback_age,
        )
    if fallback is not None and fallback_age is not None and fallback_age > MAX_FALLBACK_SESSIONS:
        return _PopulationBasis(
            "stale",
            current_distributions,
            current_distributions,
            fallback.population.trade_date,
            fallback_age,
        )
    return _PopulationBasis("insufficient", current_distributions, current_distributions, None, None)


def _build_population(
    request: BoardCrossSectionRequest,
    basis: _PopulationBasis,
    current_sample: int,
    total_count: int,
) -> BoardPopulation:
    identity = PopulationVersionIdentity(
        board=request.board,
        trade_date=request.trade_date,
        phase=request.phase,
        data_version=request.data_version,

        status=basis.status,
        fallback_date=basis.fallback_date,
        fallback_age=basis.fallback_age,
        merge_epoch=request.merge_epoch,
        reference_hash=hashlib.sha256(
            repr(tuple((name, tuple(values)) for name, values in sorted(basis.reference_values.items()))).encode()
        ).hexdigest(),
    )
    population_version = BuildPopulationVersion(identity)
    return BoardPopulation(
        trade_date=request.trade_date,
        phase=request.phase,
        board=request.board,
        data_version=request.data_version,

        population_version=population_version,
        sample_size=current_sample,
        missing_count=max(0, total_count - current_sample),
        liquidity_p50=CalculateScoringQuantile(basis.population_source.get("amount_median_20d", ()), 0.50),
        liquidity_p80=CalculateScoringQuantile(basis.population_source.get("amount_median_20d", ()), 0.80),
        fallback_trade_date=basis.fallback_date,
        fallback_age_sessions=basis.fallback_age,
        status=basis.status,
    )


def _project_board_features(
    ordered: Sequence[FeatureSnapshot],
    population: BoardPopulation,
    reference_values: Mapping[str, Sequence[float]],
    request: BoardCrossSectionRequest,
    *,
    policy: BoardStrategyPolicy | None = None,
) -> tuple[tuple[FeatureSnapshot, ...], Mapping[str, CrossSectionStats]]:
    def project(
        item: FeatureSnapshot,
        values: Mapping[str, float | None],
        normalization: Mapping[str, CrossSectionStats],
    ) -> FeatureSnapshot:
        if policy is None:
            supported = item.board_supported_weight
            reliability = CalculateBaseReliability(values)
        else:
            supported = _supported_weight(item, values, policy, request.phase)
            reliability = supported
        group = request.competition_groups.get(item.quote.code) if request.competition_groups else None
        group_id, group_source, group_version = group if group is not None else BuildDefaultCompetitionGroup(item)
        missing_fields = tuple(sorted(name for name, value in values.items() if IsValueMissing(value)))
        missing_reasons = {
            name: (
                "board cross-section sample is insufficient"
                if population.status in {"stale", "insufficient"} and name.endswith("_score")
                else "upstream value missing"
            )
            for name in missing_fields
        }
        return replace(
            item,
            values=values,
            normalization=normalization,
            missing_fields=tuple(sorted(set(item.missing_fields).union(missing_fields))),
            missing_reasons={**item.missing_reasons, **missing_reasons},
            board_data_reliability=_cap_reliability(reliability, population.status),
            board_supported_weight=supported,
            board_policy_id=policy.policy_id if policy is not None else item.board_policy_id,
            board_policy_version=policy.version if policy is not None else item.board_policy_version,
            board_population=population,
            merge_epoch=request.merge_epoch,
            competition_group_id=group_id,
            competition_group_source=group_source,
            competition_group_version=group_version,
            liquidity_bucket=ClassifyLiquidityBucket(
                item.optional_value("amount_median_20d"),
                population.liquidity_p50,
                population.liquidity_p80,
            ),
            parameter_status=population.status,
        )

    return NormalizeScoringFeatures(ordered, reference_values, population.population_version, project=project)


def _cap_reliability(reliability: float, status: str) -> float:
    return min(reliability, 0.84) if status in {"stale", "insufficient"} else reliability


def _supported_weight(
    item: FeatureSnapshot,
    values: Mapping[str, float | None],
    policy: BoardStrategyPolicy,
    phase: str,
) -> float:
    return SupportedWeight(
        policy.strategy,
        _strategy_scoring_values(item, policy.strategy, values),
        policy.local_weights,
        phase=phase,
    )


def ApplyBoardPolicy(
    cross_section: BoardCrossSection,
    strategy: Strategy,
    policy: BoardStrategyPolicy,
) -> tuple[FeatureSnapshot, ...]:
    if policy.strategy is not strategy or policy.board is not cross_section.board:
        raise ValueError("board policy does not match cross-section")
    result: list[FeatureSnapshot] = []
    for item in cross_section.features:
        supported = _supported_weight(item, item.values, policy, cross_section.phase)
        result.append(
            replace(
                item,
                board_data_reliability=_cap_reliability(supported, item.parameter_status),
                board_supported_weight=supported,
                board_policy_id=policy.policy_id,
                board_policy_version=policy.version,
            )
        )
    return tuple(result)


def ProjectBoardPolicy(
    cross_section: BoardCrossSection,
    strategy: Strategy,
    policy: BoardStrategyPolicy,
    features: Sequence[FeatureSnapshot],
) -> tuple[FeatureSnapshot, ...]:
    """Project fresh inputs against the fixed board reference, regardless of batch size."""

    if policy.strategy is not strategy or policy.board is not cross_section.board:
        raise ValueError("board policy does not match cross-section")
    ordered = _ordered_board_features(features, cross_section.board)
    request = BoardCrossSectionRequest(
        features=ordered,
        board=cross_section.board,
        merge_epoch=cross_section.merge_epoch,
        trade_date=cross_section.trade_date,
        phase=cross_section.phase,
        data_version=cross_section.data_version,

    )
    enriched, _ = _project_board_features(
        ordered,
        cross_section.population,
        cross_section.reference_values,
        request,
        policy=policy,
    )
    return enriched


def EnrichBoardFeatures(
    strategy: Strategy,
    policy: BoardStrategyPolicy,
    request: BoardCrossSectionRequest,
) -> tuple[FeatureSnapshot, ...]:
    """Build and apply one board policy for callers without a cross-section cache."""

    if request.board is not policy.board:
        raise ValueError("board cross-section request does not match policy")
    cross_section = BuildBoardCrossSection(request)
    return ApplyBoardPolicy(cross_section, strategy, policy)


@lru_cache(maxsize=32)
def _missing_value_policy(penalties: tuple[tuple[str, float], ...]) -> MissingValuePolicy:
    """Reuse only identical ordered field penalties, never a stock's missing-value assessment."""
    return MissingValuePolicy(tuple(
        MissingFieldRule(field, MissingSeverity.GENERAL, Decimal(str(penalty)), False)
        for field, penalty in penalties
    ))


def ScoreBoardStrategy(snapshot: FeatureSnapshot, policy: BoardStrategyPolicy) -> LocalScoreResult:
    if snapshot.quote.board is not policy.board:
        raise ValueError("board score policy does not match snapshot board")
    values = _strategy_scoring_values(snapshot, policy.strategy, snapshot.values)
    if values is not snapshot.values:
        filled = {
            name for name in ("quality_score", "value_score", "growth_score") if values[name] is not None
        }
        snapshot = replace(
            snapshot, values=values, missing_fields=tuple(name for name in snapshot.missing_fields if name not in filled),
        )
    if policy.strategy is Strategy.TOMORROW:
        components = {
            "tail_structure": WeightedScore(
                {
                    "tail_return_30m": snapshot.value("tail_return_30m"),
                    "tail_volume_ratio": snapshot.value("tail_volume_ratio"),
                    "close_location": snapshot.value("close_location"),
                },
                policy.local_component_weights["tail_structure"],
            ),
            "turnover_flow": WeightedScore(
                {
                    "turnover_shock_score": snapshot.value("turnover_shock_score"),
                    "amount_shock_score": snapshot.value("amount_shock_score"),
                    "flow_confirmation_score": snapshot.value("flow_confirmation_score"),
                },
                policy.local_component_weights["turnover_flow"],
            ),
            "trend": WeightedScore(
                {
                    "ma20_60_position": snapshot.value("ma20_60_position"),
                    "ma_slope": snapshot.value("ma_slope"),
                    "breakout_20d": snapshot.value("breakout_20d"),
                },
                policy.local_component_weights["trend"],
            ),
            "stability": WeightedScore(
                {
                    "low_volatility_score": snapshot.value("low_volatility_score"),
                    "low_drawdown_score": snapshot.value("low_drawdown_score"),
                },
                policy.local_component_weights["stability"],
            ),
            "market_state": {"risk_on": 60.0, "neutral": 50.0, "risk_off": 40.0}.get(snapshot.market_regime, 50.0),
            "entry_quality": snapshot.value("entry_quality"),
        }
    elif policy.strategy is Strategy.D25:
        components = {
            "trend": WeightedScore(
                {
                    "ma20_60_structure": snapshot.value("ma20_60_structure"),
                    "ma_slope": snapshot.value("ma_slope"),
                    "breakout_20d": snapshot.value("breakout_20d"),
                },
                policy.local_component_weights["trend"],
            ),
            "quality_value": WeightedScore(
                {
                    "quality_score": snapshot.value("quality_score"),
                    "value_score": snapshot.value("value_score"),
                    "growth_score": snapshot.value("growth_score"),
                },
                policy.local_component_weights["quality_value"],
            ),
            "stability": WeightedScore(
                {
                    "low_volatility_score": snapshot.value("low_volatility_score"),
                    "low_drawdown_score": snapshot.value("low_drawdown_score"),
                },
                policy.local_component_weights["stability"],
            ),
            "flow_liquidity": WeightedScore(
                {
                    "amount_percentile_20d": snapshot.value("amount_percentile_20d"),
                    "turnover_shock_score": snapshot.value("turnover_shock_score"),
                    "amount_shock_score": snapshot.value("amount_shock_score"),
                },
                policy.local_component_weights["flow_liquidity"],
            ),
            "entry_quality": snapshot.value("entry_quality"),
        }
    else:
        raise ValueError("long has no board score")
    result = Compose(components, policy.local_weights)
    penalties = tuple(
        (field, weight * inner_weight * 50.0)
        for component, weight in policy.local_weights.items()
        if component != "market_state"
        for field, inner_weight in (
            ((component, 1.0),) if component == "entry_quality" else policy.local_component_weights[component].items()
        )
    )
    quality = AssessMissingValues(snapshot, _missing_value_policy(penalties))
    penalty = float(quality.quality_penalty)
    financial_weights = policy.local_component_weights.get("quality_value", {})
    financial_contribution = sum(
        (
            (snapshot.optional_value(key) or 0.0) * weight * policy.local_weights.get("quality_value", 0.0)
            for key, weight in financial_weights.items()
        ),
        0.0,
    )
    growth_contribution = (
        (snapshot.optional_value("growth_score") or 0.0)
        * financial_weights.get("growth_score", 0.0)
        * policy.local_weights.get("quality_value", 0.0)
    )
    return LocalScoreResult(
        components={
            **result.components,
            "quality_penalty": penalty,
            "financial_contribution": financial_contribution,
            "growth_contribution": growth_contribution,
        },
        base_score=Clamp(result.base_score - penalty),
    )


def MissingReliabilityFields(
    snapshot: FeatureSnapshot, strategy: Strategy, fields: tuple[str, ...]
) -> tuple[str, ...]:
    """Use the same visible financial observations and finite-value test as the board score."""
    values = _strategy_scoring_values(snapshot, strategy, snapshot.values)
    return tuple(name for name in fields if IsValueMissing(values.get(name)))


def _strategy_scoring_values(
    snapshot: FeatureSnapshot, strategy: Strategy, values: Mapping[str, float | None]
) -> Mapping[str, float | None]:
    scores = VisibleD25FinancialScores(snapshot) if strategy is Strategy.D25 else None
    if scores is None:
        return values
    return {
        **values,
        "quality_score": scores.quality,
        "value_score": scores.value,
        "growth_score": scores.growth,
    }


__all__ = [

    "BoardCrossSection",
    "BoardCrossSectionRequest",
    "MAX_FALLBACK_SESSIONS",
    "MIN_BOARD_SAMPLE",
    "ApplyBoardPolicy",
    "BuildBoardCrossSection",
    "EnrichBoardFeatures",
    "ProjectBoardPolicy",
    "MissingReliabilityFields",
    "ScoreBoardStrategy",
    "SupportedWeight",
]
