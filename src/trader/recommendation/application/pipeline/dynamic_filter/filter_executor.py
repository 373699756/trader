"""Read-only scored-strategy feature assembly and deterministic local selection."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import date, datetime

from trader.recommendation.application.pipeline.dynamic_standardize.dynamic_feature_builder import (
    AssembleScoredFeatures,
    FeatureCalculationPort,
    FeatureCalculationService,
    ScoredSelectionNotReadyError,
)
from trader.recommendation.domain.candidate.filters import QuoteFreshnessBasis
from trader.recommendation.application.pipeline.policy import RecommendationPolicy
from trader.recommendation.application.ports.market_data import DataPlaneReadPort
from trader.recommendation.domain.market.data_plane import MarketDataPlaneSnapshot
from trader.recommendation.domain.market.models import Board, FeatureSnapshot
from trader.recommendation.domain.publication.models import ScoredSelectionResult, Strategy
from trader.recommendation.domain.selection.ranking import MinimumSelectionScore
from trader.recommendation.domain.selection.scored_selection import (
    BoardCrossSectionFallback,
    DirectedCandidateQualifications,
    FilterCandidateInputs,
    FilteredCandidateInputs,
    PlanQuoteRefresh,
    PlanScoredCandidates,
    ScoredCandidatePlan,
    ScoredSelectionPolicy,
    ScoredSelectionRequest,
    ScoreLocalEvidence,
    SelectScored,
)

_SUPPORTED_BOARDS = (Board.MAIN, Board.CHINEXT, Board.STAR)


@dataclass(frozen=True)
class ScoredSelectionOptions:
    evaluated_at: datetime
    max_age_seconds: float
    phase: str = "tomorrow"
    fallbacks: Mapping[Board, BoardCrossSectionFallback] | None = None
    candidate_features: tuple[FeatureSnapshot, ...] | None = None
    strategy: Strategy = Strategy.TOMORROW
    population_evaluated_at: datetime | None = None
    population_max_age_seconds: float | None = None
    minimum_history_sessions: int = 20
    model_input_eligible_codes: frozenset[str] | None = None
    require_profile_history_window: bool = True
    population_quote_freshness_basis: QuoteFreshnessBasis = QuoteFreshnessBasis.EVALUATION
    candidate_qualifications: DirectedCandidateQualifications | None = None


@dataclass(frozen=True)
class ScoredSelectionIdentity:
    trade_date: date
    data_version: str
    merge_epoch: str


class ScoredSelectionUseCase:
    def __init__(
        self,
        reader: DataPlaneReadPort,
        policy: RecommendationPolicy,
        feature_calculation: FeatureCalculationPort | None = None,
    ) -> None:
        self._reader = reader
        self._policy = policy
        self._feature_calculation = (
            feature_calculation if feature_calculation is not None else FeatureCalculationService()
        )

    def execute(
        self,
        *,
        evaluated_at: datetime,
        max_age_seconds: float,
        phase: str = "tomorrow",
        fallbacks: Mapping[Board, BoardCrossSectionFallback] | None = None,
    ) -> ScoredSelectionResult:
        snapshot = self._reader.snapshot()
        return SelectScoredSnapshot(
            snapshot,
            self._policy,
            ScoredSelectionOptions(
                evaluated_at=evaluated_at,
                max_age_seconds=max_age_seconds,
                phase=phase,
                fallbacks=fallbacks,
            ),
            feature_calculation=self._feature_calculation,
        )


def SelectScoredSnapshot(
    snapshot: MarketDataPlaneSnapshot,
    policy: RecommendationPolicy,
    options: ScoredSelectionOptions,
    *,
    feature_calculation: FeatureCalculationPort | None = None,
) -> ScoredSelectionResult:
    evaluated_at = options.evaluated_at
    if snapshot.daily_features is None or snapshot.market is None:
        raise ScoredSelectionNotReadyError("coherent_market_epoch_unavailable")
    if evaluated_at.date() != snapshot.market.trade_date:
        raise ScoredSelectionNotReadyError("market_epoch_trade_date_mismatch")
    epoch_times = [
        snapshot.daily_features.observed_at,
        snapshot.daily_features.received_at,
        snapshot.market.observed_at,
        snapshot.market.received_at,
    ]
    if snapshot.candidate_quotes is not None:
        epoch_times.extend(
            (
                snapshot.candidate_quotes.observed_at,
                snapshot.candidate_quotes.received_at,
            )
        )
    if snapshot.research is not None:
        epoch_times.extend((snapshot.research.observed_at, snapshot.research.received_at))
    if max(epoch_times) > evaluated_at:
        raise ScoredSelectionNotReadyError("market_epoch_from_future")
    calculator = feature_calculation if feature_calculation is not None else FeatureCalculationService()
    features = calculator.calculate(snapshot)
    merge_epochs = {feature.merge_epoch for feature in features}
    if len(merge_epochs) != 1:
        raise ScoredSelectionNotReadyError("feature_merge_epoch_mismatch")
    return SelectScoredFeatures(
        features,
        policy,
        options,
        ScoredSelectionIdentity(
            trade_date=snapshot.market.trade_date,
            data_version=snapshot.market.version,
            merge_epoch=next(iter(merge_epochs)),
        ),
    )


def SelectScoredFeatures(
    features: Sequence[FeatureSnapshot],
    policy: RecommendationPolicy,
    options: ScoredSelectionOptions,
    identity: ScoredSelectionIdentity,
    *,
    execution_gate_reasons: Mapping[str, str] | None = None,
) -> ScoredSelectionResult:
    """Select scored candidates from an already coherent point-in-time population."""

    return SelectScored(
        _selection_request(
            features,
            policy,
            options,
            identity,
            execution_gate_reasons=execution_gate_reasons,
        )
    )


def ScoreFeatureEvidence(
    features: Sequence[FeatureSnapshot],
    policy: RecommendationPolicy,
    options: ScoredSelectionOptions,
    identity: ScoredSelectionIdentity,
    *,
    execution_gate_reasons: Mapping[str, str] | None = None,
) -> ScoredSelectionResult:
    return ScoreLocalEvidence(
        _selection_request(features, policy, options, identity, execution_gate_reasons=execution_gate_reasons)
    )


def PlanScoredFeatureCandidates(
    features: Sequence[FeatureSnapshot],
    policy: RecommendationPolicy,
    options: ScoredSelectionOptions,
    identity: ScoredSelectionIdentity,
) -> ScoredCandidatePlan:
    """Build the strategy-owned eligible reserve before any board cap is applied."""

    request = _selection_request(features, policy, options, identity)
    if request.phase == "candidate_discovery" and request.candidate_features is None:
        return PlanQuoteRefresh(FilterCandidateInputs(request))
    return PlanScoredCandidates(request)


def FilterFeatureCandidates(
    features: Sequence[FeatureSnapshot],
    policy: RecommendationPolicy,
    options: ScoredSelectionOptions,
    identity: ScoredSelectionIdentity,
    *,
    execution_gate_reasons: Mapping[str, str] | None = None,
    population_qualifications: FilteredCandidateInputs | None = None,
) -> FilteredCandidateInputs:
    return FilterCandidateInputs(
        _selection_request(features, policy, options, identity, execution_gate_reasons=execution_gate_reasons),
        population_qualifications=population_qualifications,
        candidate_qualifications=options.candidate_qualifications,
    )


def _selection_request(
    features: Sequence[FeatureSnapshot],
    policy: RecommendationPolicy,
    options: ScoredSelectionOptions,
    identity: ScoredSelectionIdentity,
    *,
    execution_gate_reasons: Mapping[str, str] | None = None,
) -> ScoredSelectionRequest:
    evaluated_at = options.evaluated_at
    population = tuple(features)
    if evaluated_at.date() != identity.trade_date:
        raise ScoredSelectionNotReadyError("market_epoch_trade_date_mismatch")
    if not population:
        raise ScoredSelectionNotReadyError("coherent_market_epoch_unavailable")
    population_evaluated_at = options.population_evaluated_at or evaluated_at
    return ScoredSelectionRequest(
        features=population,
        evaluated_at=evaluated_at,
        trade_date=identity.trade_date.isoformat(),
        phase=options.phase,
        data_version=identity.data_version,
        merge_epoch=identity.merge_epoch,
        policy=_selection_policy(policy, options),
        candidate_features=options.candidate_features,
        fallbacks=options.fallbacks or {},
        execution_gate_reasons=execution_gate_reasons or {},
        population_evaluated_at=population_evaluated_at,
        population_max_age_seconds=options.population_max_age_seconds,
        minimum_history_sessions=options.minimum_history_sessions,
        model_input_eligible_codes=options.model_input_eligible_codes,
        require_profile_history_window=options.require_profile_history_window,
        population_quote_freshness_basis=options.population_quote_freshness_basis,
    )


def _selection_policy(
    policy: RecommendationPolicy,
    options: ScoredSelectionOptions,
) -> ScoredSelectionPolicy:
    board_policies = {
        board: board_policy
        for board in _SUPPORTED_BOARDS
        if (board_policy := policy.board_policy(options.strategy, board)) is not None
    }
    minimum_score = MinimumSelectionScore(
        options.strategy,
        policy.selection.thresholds,
        phase=options.phase,
        observation_margin=policy.selection.observation_margin,
    )
    return ScoredSelectionPolicy(
        board_policies=board_policies,
        risk_rules=policy.risk_rules,
        max_age_seconds=options.max_age_seconds,
        local_risk_cap=policy.fusion.local_risk_cap,
        top_k=min(policy.selection.default_top_k, 10),
        minimum_local_score=minimum_score if minimum_score is not None else 100.0,
        hard_filter=policy.hard_filter,
        company_scoring=policy.company_scoring,
        strategy=options.strategy,
    )


__all__ = [
    "ScoredSelectionNotReadyError",
    "ScoredSelectionOptions",
    "ScoredSelectionUseCase",
    "AssembleScoredFeatures",
    "PlanScoredFeatureCandidates",
    "SelectScoredFeatures",
    "SelectScoredSnapshot",
]
