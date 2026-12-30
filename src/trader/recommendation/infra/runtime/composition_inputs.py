"""Immutable dependency bundles consumed by the sole composition root."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime

from trader.infra.settings import RuntimeSettings
from trader.recommendation.application.long_runtime import LongRuntime
from trader.recommendation.application.pipeline.freeze_publish.draft_index import UnifiedFreezeDraftIndex
from trader.recommendation.application.pipeline.freeze_publish.event_stream import UnifiedFreezeEventStream
from trader.recommendation.application.pipeline.freeze_publish.freeze_coordinator import ScoredFreezeCoordinator
from trader.recommendation.application.pipeline.freeze_publish.freeze_events import FreezeObservation
from trader.recommendation.application.pipeline.freeze_publish.freeze_observers import (
    AsyncFreezeObserver,
    FreezeEventConsumer,
)
from trader.recommendation.application.pipeline.freeze_publish.history_views import HistoryReadViews
from trader.recommendation.application.pipeline.freeze_publish.read_only_queries import UnifiedFreezeQueries
from trader.recommendation.application.pipeline.freeze_publish.snapshot_publisher import UnifiedFreezeIndex
from trader.recommendation.application.pipeline.local_score.model_capability import PublishedModelScoringService
from trader.recommendation.application.ports.freeze_records import FreezeRecordPort
from trader.recommendation.application.runtime.cadence import CadencePolicy
from trader.recommendation.application.runtime.latency import LatencyWaterfall
from trader.recommendation.application.runtime.run_scope import RecommendationRunScope
from trader.recommendation.domain.publication.model_use import LoadedForecastModel
from trader.recommendation.domain.publication.models import Strategy
from trader.recommendation.infra.deepseek.budget import DeepSeekBudgetLedger
from trader.recommendation.infra.deepseek.cache import ReviewCache
from trader.recommendation.infra.market_data.company_eligibility import CompanyEligibility
from trader.recommendation.infra.market_data.market_feature_service import MarketFeatureService
from trader.recommendation.infra.market_data.published_input_preloader import PublishedInputPreloader
from trader.recommendation.infra.market_data.trading_calendar import ChinaTradingCalendar
from trader.recommendation.infra.persistence.freeze_trace_index import SQLiteFreezeTraceIndex
from trader.recommendation.infra.persistence.outcome_evidence_index import SQLiteOutcomeEvidenceIndex
from trader.recommendation.infra.persistence.publication_sequence import PublicationSequence
from trader.recommendation.infra.runtime.application_system import (
    ApplicationSystem,
    ApplicationT,
    RuntimeWorkerResources,
    WebServicesT,
)
from trader.recommendation.infra.settings.models import LongWatchlist, StrategySettings
from trader.training.infra.history.profile_inspection import StartupProfileInspections


@dataclass(frozen=True)
class RecommendationConfiguration:
    runtime: RuntimeSettings
    strategy: StrategySettings
    watchlist: LongWatchlist
    startup_profile_inspections: StartupProfileInspections | None


@dataclass(frozen=True)
class RuntimeBuildContext:
    settings: RuntimeSettings
    strategy: StrategySettings
    watchlist: LongWatchlist
    effective_config_version: str
    now: Callable[[], datetime]
    latency: LatencyWaterfall
    cadence_policy: CadencePolicy
    workers: RuntimeWorkerResources
    owns_shared_runtime: bool


@dataclass(frozen=True)
class RuntimePersistenceContext:
    sequence: PublicationSequence
    records: FreezeRecordPort
    budget: DeepSeekBudgetLedger
    outcomes: SQLiteOutcomeEvidenceIndex


@dataclass(frozen=True)
class SharedRecommendationInputs:
    workers: RuntimeWorkerResources
    market: MarketFeatureService
    budget: DeepSeekBudgetLedger
    review_cache: ReviewCache
    input_preloader: PublishedInputPreloader
    run_scope: RecommendationRunScope
    eligibility: CompanyEligibility

    @classmethod
    def from_primary(
        cls, primary: ApplicationSystem[SQLiteFreezeTraceIndex, SQLiteOutcomeEvidenceIndex, WebServicesT, ApplicationT],
    ) -> SharedRecommendationInputs:
        return cls(
            workers=primary.workers,
            market=primary.market_data,
            budget=primary.budget,
            review_cache=primary.review_cache,
            input_preloader=primary.input_preloader,
            run_scope=primary.run_scope,
            eligibility=primary.eligibility,
        )


@dataclass(frozen=True)
class RuntimeMarketInputs:
    calendar: ChinaTradingCalendar
    run_scope: RecommendationRunScope
    eligibility: CompanyEligibility
    market_data: MarketFeatureService


@dataclass(frozen=True)
class RuntimeScoringContext:
    service: PublishedModelScoringService
    forecasts: tuple[LoadedForecastModel, ...]
    tomorrow_ready: bool
    d25_ready: bool

    def authorized_strategies(self) -> frozenset[Strategy]:
        status = self.service.status()
        if status is None:
            return frozenset()
        return frozenset(
            strategy for strategy, head in status.heads.items()
            if head.is_enabled and head.production_authority
        )


@dataclass(frozen=True)
class RuntimePublicationContext:
    freeze_index: UnifiedFreezeIndex
    freeze_drafts: UnifiedFreezeDraftIndex
    research_trace: SQLiteFreezeTraceIndex
    long_runtime: LongRuntime
    freeze_queries: UnifiedFreezeQueries
    history_views: HistoryReadViews
    freeze_events: UnifiedFreezeEventStream
    tomorrow_freezer: ScoredFreezeCoordinator
    d25_freezer: ScoredFreezeCoordinator
    observer: AsyncFreezeObserver[FreezeObservation]


@dataclass(frozen=True)
class RuntimePublicationDependencies:
    next_sequence: Callable[[], int]
    records: FreezeRecordPort
    market_data: MarketFeatureService
    outcomes: SQLiteOutcomeEvidenceIndex
    additional_observers: tuple[FreezeEventConsumer[FreezeObservation], ...] = ()


__all__ = [
    "RecommendationConfiguration",
    "RuntimeBuildContext",
    "RuntimePersistenceContext",
    "RuntimeMarketInputs",
    "RuntimeScoringContext",
    "RuntimePublicationContext",
    "RuntimePublicationDependencies",
    "SharedRecommendationInputs",
]
