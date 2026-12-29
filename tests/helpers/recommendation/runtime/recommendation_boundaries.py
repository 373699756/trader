from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from datetime import datetime, timedelta
from pathlib import Path

from tests.helpers.recommendation.configuration import SyntheticBoardCodes
from tests.helpers.recommendation.publication.tomorrow_projection import EVALUATED_AT, _verified_feature
from trader.recommendation.application.pipeline.candidate_pool.candidate_builder import (
    CandidatePlanSet,
    CandidateRefreshPlan,
)
from trader.recommendation.application.pipeline.candidate_pool.candidate_pipeline import CandidatePipelineResult
from trader.recommendation.application.pipeline.candidate_pool.candidate_pool_service import (
    CandidateFilteringPort,
    CandidateFilteringService,
)
from trader.recommendation.application.pipeline.dynamic_filter.filter_executor import (
    AssembleScoredFeatures,
    ScoredSelectionIdentity,
    ScoredSelectionOptions,
)
from trader.recommendation.application.pipeline.dynamic_standardize.dynamic_feature_builder import (
    FeatureCalculationPort,
)
from trader.recommendation.application.pipeline.final_selection.freeze_projection import ScoredLocalProjection
from trader.recommendation.application.pipeline.final_selection.grouped_ranking import (
    RankingSelectionPort,
    RankingSelectionResult,
    RankingSelectionService,
)
from trader.recommendation.application.pipeline.local_score.base_scoring import (
    LocalScoringContext,
    LocalScoringPort,
    LocalScoringService,
)
from trader.recommendation.application.pipeline.policy import RecommendationPolicy
from trader.recommendation.application.pipeline.stage_output import PipelineStageOutput
from trader.recommendation.application.ports.loaded_profile import (
    ModelScoreBatch,
    ModelScoringContext,
    ScoringHeadRuntimeStatus,
    ScoringProfileRuntimeStatus,
)
from trader.recommendation.application.ports.scoring import ScoredNativeInput
from trader.recommendation.domain.market.data_plane import MarketDataPlaneSnapshot
from trader.recommendation.domain.market.models import FeatureSnapshot
from trader.recommendation.domain.outcomes.prediction_target import PredictionTarget
from trader.recommendation.domain.publication.models import Strategy
from trader.recommendation.domain.risk.downside import DownsideAssessment
from trader.recommendation.domain.scoring.profile_identity import TomorrowScoreScale
from trader.recommendation.domain.selection.scored_selection import FilteredCandidateInputs
from trader.recommendation.infra.policy_settings import BuildRecommendationPolicy
from trader.recommendation.infra.settings.loading import LoadStrategySettings


def BuildRecommendationFeatures(
    factory: Callable[[str, datetime], FeatureSnapshot],
    *,
    prefixes: tuple[str, ...] = ("600", "300", "688"),
    per_board: int = 100,
) -> tuple[FeatureSnapshot, ...]:
    return tuple(
        _verified_feature(factory(code, EVALUATED_AT - timedelta(seconds=10)))
        for prefix in prefixes
        for code in SyntheticBoardCodes(per_board, prefix=prefix)
    )


PROJECT_ROOT = Path(__file__).resolve().parents[4]

SOURCE_ROOT = PROJECT_ROOT / "src" / "trader"

SHANGHAI = EVALUATED_AT.tzinfo


class RecordingCandidateFiltering(CandidateFilteringPort):
    def __init__(self, delegate: CandidateFilteringService) -> None:
        self._delegate = delegate
        self.plan_calls = 0
        self.refresh_calls = 0

    def plan(
        self,
        population: Sequence[FeatureSnapshot],
        candidate_features: Sequence[FeatureSnapshot] | None,
        *,
        evaluated_at: datetime,
        data_version: str,
        apply_model_eligibility: bool = True,
    ) -> CandidatePlanSet:
        self.plan_calls += 1
        return self._delegate.plan(
            population,
            candidate_features,
            evaluated_at=evaluated_at,
            data_version=data_version,
            apply_model_eligibility=apply_model_eligibility,
        )

    def plan_observed(
        self,
        source: PipelineStageOutput[FeatureSnapshot],
        *,
        evaluated_at: datetime,
        data_version: str,
        monotonic: Callable[[], float],
        apply_model_eligibility: bool = True,
    ) -> CandidatePipelineResult:
        self.plan_calls += 1
        return self._delegate.plan_observed(
            source,
            evaluated_at=evaluated_at,
            data_version=data_version,
            monotonic=monotonic,
            apply_model_eligibility=apply_model_eligibility,
        )

    def refresh(
        self,
        population: tuple[FeatureSnapshot, ...],
        initial_plans: CandidatePlanSet,
        *,
        evaluated_at: datetime,
        data_version: str,
        refresh_quotes: Callable[[tuple[str, ...]], Sequence[FeatureSnapshot]],
        can_refresh: Callable[[], bool],
    ) -> CandidateRefreshPlan:
        self.refresh_calls += 1
        return self._delegate.refresh(
            population,
            initial_plans,
            evaluated_at=evaluated_at,
            data_version=data_version,
            refresh_quotes=refresh_quotes,
            can_refresh=can_refresh,
        )


class RecordingLocalScoring(LocalScoringPort):
    def __init__(self, delegate: LocalScoringService) -> None:
        self._delegate = delegate
        self.calls = 0

    def score(
        self,
        native_input: ScoredNativeInput,
        policy: RecommendationPolicy,
        *,
        sequence: int,
        context: LocalScoringContext | None = None,
    ) -> ScoredLocalProjection:
        self.calls += 1
        return self._delegate.score(native_input, policy, sequence=sequence, context=context)


class RecordingFeatureCalculation(FeatureCalculationPort):
    def __init__(self) -> None:
        self.calls = 0

    def calculate(self, snapshot: MarketDataPlaneSnapshot) -> tuple[FeatureSnapshot, ...]:
        self.calls += 1
        return AssembleScoredFeatures(snapshot)


class RecordingRiskControl:
    def __init__(self) -> None:
        self.calls = 0

    def assess(self, features: FeatureSnapshot, strategy: Strategy) -> DownsideAssessment:
        del features, strategy
        self.calls += 1
        return DownsideAssessment("observe", ("trend_breakdown",), 1.0, 0.0, -1.0, "fixture")


class RecordingRankingSelection(RankingSelectionPort):
    def __init__(self, delegate: RankingSelectionService) -> None:
        self._delegate = delegate
        self.calls = 0

    def select(
        self,
        features: Sequence[FeatureSnapshot],
        policy: RecommendationPolicy,
        options: ScoredSelectionOptions,
        identity: ScoredSelectionIdentity,
        *,
        execution_gate_reasons: Mapping[str, str] | None = None,
        population_qualifications: FilteredCandidateInputs | None = None,
    ) -> RankingSelectionResult:
        self.calls += 1
        return self._delegate.select(
            features,
            policy,
            options,
            identity,
            execution_gate_reasons=execution_gate_reasons,
            population_qualifications=population_qualifications,
        )


class RecordingModelCapability:
    def __init__(self) -> None:
        self.score_calls = 0
        target = PredictionTarget(Strategy.TOMORROW, 500)
        head = ScoringHeadRuntimeStatus(
            is_enabled=True,
            profile_id="v2",
            model_id="tomorrow-fixture",
            model_hash="a" * 64,
            scoring_version="published-batch",
            activation_basis="trained_artifact",
            historical_status="historical_data_insufficient",
            historical_failure_reasons=("point_in_time_not_proven",),
            monitoring_mode="automatic_t1_outcome_settlement",
            automatic_model_update=False,
            loss_probability_status="not_modeled",
            score_scale=TomorrowScoreScale("v2"),
            prediction_target=target,
        )
        self.profile_status = ScoringProfileRuntimeStatus(head.profile_id, {target.strategy: head})
        self.batch = ModelScoreBatch(
            head.scoring_version,
            {},
            (),
            (),
            score_scale=head.score_scale,
            score_model_id=head.model_id,
            prediction_target=target,
        )

    def uses_model(self, strategy: Strategy) -> bool:
        del strategy
        return True

    def history_required_sessions(self, strategy: Strategy) -> int:
        del strategy
        return 61

    def is_input_eligible(self, strategy: Strategy, feature: FeatureSnapshot) -> bool:
        del strategy, feature
        return True

    def score(
        self,
        strategy: Strategy,
        features: Sequence[FeatureSnapshot],
        *,
        context: ModelScoringContext | None = None,
    ) -> ModelScoreBatch:
        del strategy, features, context
        self.score_calls += 1
        return self.batch

    def status(self) -> ScoringProfileRuntimeStatus:
        return self.profile_status


def BuildRuntimePolicy() -> RecommendationPolicy:
    return BuildRecommendationPolicy(LoadStrategySettings(PROJECT_ROOT / "config" / "strategy.json"))
