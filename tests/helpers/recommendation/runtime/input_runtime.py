from __future__ import annotations

import time
from collections.abc import Callable, Sequence
from datetime import datetime
from pathlib import Path
from unittest.mock import create_autospec

from tests.helpers.recommendation.cycle_fixture import CycleFixture, CycleFixtureDependencies
from tests.helpers.recommendation.pipeline_helpers import ObservedMarketBatch
from trader.recommendation.application.long_runtime import LongRuntime
from trader.recommendation.application.pipeline.freeze_publish.draft_index import UnifiedFreezeDraftIndex
from trader.recommendation.application.pipeline.policy import RecommendationPolicy
from trader.recommendation.application.ports.market_data import FullMarketFeatureBatch
from trader.recommendation.application.ports.read_only_queries import InputQualityStatus
from trader.recommendation.application.ports.runtime import CycleRequest, PipelineTaskRequest
from trader.recommendation.application.runtime.cadence import PipelineTask
from trader.recommendation.application.runtime.round_inputs import ProfileRoundInputs
from trader.recommendation.application.runtime.schedule import SHANGHAI
from trader.recommendation.domain.evidence.pipeline import PipelineStageKey
from trader.recommendation.domain.market.models import FeatureSnapshot, MarketQuote
from trader.recommendation.domain.market.refresh import IntradayRefreshResult, ResearchRefreshResult
from trader.recommendation.domain.publication.models import Strategy
from trader.recommendation.infra.policy_settings import BuildRecommendationPolicy
from trader.recommendation.infra.settings.loading import LoadStrategySettings

PROJECT_ROOT = Path(__file__).resolve().parents[4]


def PipelineFacetCount(status: InputQualityStatus, stage_key: PipelineStageKey, facet_key: str) -> int:
    stage = status.pipeline.stage(stage_key)
    return next(item.count for item in stage.facets if item.key == facet_key)


TEST_NOW = datetime(2026, 8, 12, 14, 0, tzinfo=SHANGHAI)


class MarketFixture:
    def prepare_scoring_features(
        self,
        features: tuple[FeatureSnapshot, ...],
        observed_at: datetime,
        *,
        include_intraday_tail: bool,
    ) -> tuple[FeatureSnapshot, ...]:
        if not include_intraday_tail:
            return features
        return self.read_candidate_features(
            tuple(feature.quote.code for feature in features), observed_at,
            include_intraday_tail=include_intraday_tail, include_structured_research=True,
        )

    def __init__(self, features: Sequence[FeatureSnapshot]) -> None:
        self._features = tuple(features)
        self.market_fetch_count = 0
        self.candidate_quote_refresh_count = 0
        self.topk_quote_refresh_count = 0
        self.candidate_reads: list[tuple[tuple[str, ...], bool, bool]] = []
        self.candidate_requests: list[tuple[str, ...]] = []
        self.reference_requests: list[tuple[tuple[str, ...], tuple[str, ...], datetime, bool]] = []
        self.research_requests: list[tuple[str, ...]] = []
        self.requested_codes: tuple[str, ...] = ()

    def fetch_market_features(
        self,
        _observed_at: datetime,
        *,
        force: bool = False,
        deadline: datetime | None = None,
    ) -> tuple[FeatureSnapshot, ...]:
        del force, deadline
        self.market_fetch_count += 1
        return self._features

    def fetch_market_feature_batch(
        self,
        observed_at: datetime,
        *,
        force: bool = False,
        deadline: datetime | None = None,
        round_inputs: ProfileRoundInputs | None = None,
    ) -> FullMarketFeatureBatch:
        features = tuple(self.fetch_market_features(observed_at, force=force, deadline=deadline))
        return ObservedMarketBatch(features, observed_at)

    def reference_version(self) -> str:
        return "reference:fixture"

    def risk_universe_codes(self, _observed_at: datetime) -> tuple[str, ...]:
        return tuple(feature.quote.code for feature in self._features if not feature.quote.is_st)

    def refresh_stock_risk(
        self, codes: Sequence[str], observed_at: datetime, *, deadline: datetime | None = None
    ) -> ResearchRefreshResult:
        del deadline
        requested = tuple(codes)
        self.research_requests.append(requested)
        return ResearchRefreshResult(
            requested_codes=requested,
            completed_codes=requested,
            changed_codes=requested,
            covered_codes=requested,
            data_version="research:fixture",
            started_at=observed_at,
            completed_at=observed_at,
        )

    def refresh_candidate_quotes(
        self,
        codes: Sequence[str],
        _observed_at: datetime,
        *,
        force: bool = False,
        deadline: datetime | None = None,
        round_inputs: ProfileRoundInputs | None = None,
    ) -> tuple[FeatureSnapshot, ...]:
        del force, deadline
        self.candidate_quote_refresh_count += 1
        self.requested_codes = tuple(codes)
        self.candidate_requests.append(tuple(codes))
        requested = set(codes)
        return tuple(feature for feature in self._features if feature.quote.code in requested)

    def refresh_topk_quotes(
        self,
        codes: Sequence[str],
        _observed_at: datetime,
        *,
        force: bool = False,
        deadline: datetime | None = None,
    ) -> tuple[FeatureSnapshot, ...]:
        del force, deadline
        self.topk_quote_refresh_count += 1
        self.requested_codes = tuple(codes)
        requested = set(codes)
        return tuple(feature for feature in self._features if feature.quote.code in requested)

    def schedule_reference_data(
        self,
        codes: Sequence[str],
        observed_at: datetime,
        *,
        force: bool = False,
        security_master_codes: Sequence[str] | None = None,
    ) -> None:
        self.reference_requests.append((tuple(codes), tuple(security_master_codes or ()), observed_at, force))

    def read_candidate_features(
        self,
        codes: Sequence[str],
        _observed_at: datetime,
        *,
        include_intraday_tail: bool = False,
        include_structured_research: bool = False,
        observe_quotes: Callable[[tuple[MarketQuote, ...]], None] | None = None,
    ) -> tuple[FeatureSnapshot, ...]:
        self.candidate_reads.append((tuple(codes), include_intraday_tail, include_structured_research))
        requested = set(codes)
        features = tuple(feature for feature in self._features if feature.quote.code in requested)
        if observe_quotes is not None:
            observe_quotes(tuple(row.quote for row in features))
        return features

    def refresh_intraday_tail(
        self,
        codes: Sequence[str],
        _observed_at: datetime,
        *,
        deadline: datetime | None = None,
        round_inputs: ProfileRoundInputs | None = None,
    ) -> IntradayRefreshResult:
        del codes
        raise AssertionError("the local freeze path must not wait for an intraday network refresh")


def LongRuntimeFixture(*, accept: bool) -> LongRuntime:
    runtime = create_autospec(LongRuntime, instance=True, spec_set=True)
    runtime.offer_refresh.return_value = accept
    assert isinstance(runtime, LongRuntime)
    return runtime


def FreezeDependencies(
    drafts: UnifiedFreezeDraftIndex | None = None,
    *,
    now: Callable[[], datetime] = lambda: TEST_NOW.replace(hour=9),
    monotonic: Callable[[], float] | None = None,
) -> CycleFixtureDependencies:
    return CycleFixtureDependencies(
        LongRuntimeFixture(accept=True),
        PolicyFixture(),
        drafts or UnifiedFreezeDraftIndex(),
        now,
        monotonic=monotonic if monotonic is not None else time.monotonic,
    )


def CycleRequestFixture(
    observed_at: datetime,
    *,
    strategy: Strategy = Strategy.TOMORROW,
    phase: str = "close_fallback",
) -> CycleRequest:
    return CycleRequest(
        strategy,
        observed_at.date(),
        observed_at,
        phase,
        1,
        f"test:{strategy.value}:{observed_at:%Y%m%dT%H%M%S}",
        False,
        observed_at.replace(hour=14, minute=48),
    )


def PrimeScoringCache(adapter: CycleFixture, observed_at: datetime) -> None:
    adapter.market_inputs.refresh_task(PipelineTaskRequest(PipelineTask.FULL_MARKET, observed_at))
    adapter.market_inputs.refresh_task(PipelineTaskRequest(PipelineTask.CANDIDATE_QUOTES, observed_at))


def PolicyFixture() -> RecommendationPolicy:
    return BuildRecommendationPolicy(LoadStrategySettings(PROJECT_ROOT / "config" / "strategy.json"))
