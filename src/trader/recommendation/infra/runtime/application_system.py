"""Resource container for one fully composed recommendation profile."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from functools import cached_property
from typing import Generic, TypeVar

from trader.infra.cache import BoundedLruCache
from trader.infra.isolated_http import IsolatedHttpExecutor
from trader.recommendation.infra.settings.models import LongWatchlist, StrategySettings
from trader.infra.settings import RuntimeSettings
from trader.infra.shutdown import ShutdownDeadline, ShutdownReport
from trader.infra.workers import BoundedExecutor
from trader.recommendation.application.long_runtime import LongRuntime
from trader.recommendation.application.pipeline.freeze_publish.event_stream import UnifiedFreezeEventStream
from trader.recommendation.application.pipeline.freeze_publish.read_only_queries import UnifiedFreezeQueries
from trader.recommendation.application.pipeline.freeze_publish.snapshot_publisher import UnifiedFreezeIndex
from trader.recommendation.application.runtime.resource_orchestration import (
    AuxiliaryRuntimeResource,
    ApplicationResources,
    StartApplicationResources,
    StopApplicationResources,
)
from trader.recommendation.application.runtime.run_scope import RecommendationRunScope
from trader.recommendation.application.runtime.scheduler_runtime import SchedulerRuntime
from trader.recommendation.application.runtime.source_lanes import SourceLaneScheduler
from trader.recommendation.application.runtime.supervisor import RuntimeSupervisor
from trader.recommendation.domain.scoring.profile_identity import ScoringProfileId
from trader.recommendation.infra.deepseek.budget import DeepSeekBudgetLedger
from trader.recommendation.infra.deepseek.cache import ReviewCache
from trader.recommendation.infra.market_data.market_feature_service import MarketFeatureService
from trader.recommendation.infra.market_data.company_eligibility import CompanyEligibility
from trader.recommendation.infra.market_data.published_input_preloader import PublishedInputPreloader
from trader.recommendation.application.ports.freeze_records import FreezeRecordPort

ResearchTraceT = TypeVar("ResearchTraceT")
OutcomeEvidenceT = TypeVar("OutcomeEvidenceT")
WebServicesT = TypeVar("WebServicesT")
ApplicationT = TypeVar("ApplicationT")


@dataclass(frozen=True)
class RuntimeWorkerResources:
    """Worker and cache resources assembled by the composition root."""

    control_pool: BoundedExecutor
    data_pool: BoundedExecutor
    quote_pool: BoundedExecutor
    market_quote_pool: BoundedExecutor
    minute_pool: BoundedExecutor
    company_pool: BoundedExecutor
    source_lanes: SourceLaneScheduler
    market_cache: BoundedLruCache[object]
    http_executor: IsolatedHttpExecutor


@dataclass(frozen=True)
class ApplicationSystem(Generic[ResearchTraceT, OutcomeEvidenceT, WebServicesT, ApplicationT]):
    settings: RuntimeSettings
    strategy: StrategySettings
    watchlist: LongWatchlist
    create_app: Callable[[], ApplicationT]
    supervisor: RuntimeSupervisor
    scheduler: SchedulerRuntime
    records: FreezeRecordPort
    market_cache: BoundedLruCache[object]
    minute_pool: BoundedExecutor
    source_lanes: SourceLaneScheduler
    data_pool: BoundedExecutor
    quote_pool: BoundedExecutor
    market_quote_pool: BoundedExecutor
    long_runtime: LongRuntime
    freeze_queries: UnifiedFreezeQueries
    freeze_events: UnifiedFreezeEventStream
    tomorrow_index: UnifiedFreezeIndex
    tomorrow_records: FreezeRecordPort
    research_trace: ResearchTraceT
    outcome_evidence: OutcomeEvidenceT
    input_preloader: PublishedInputPreloader
    web_services: WebServicesT
    workers: RuntimeWorkerResources
    market_data: MarketFeatureService
    eligibility: CompanyEligibility
    budget: DeepSeekBudgetLedger
    review_cache: ReviewCache
    run_scope: RecommendationRunScope
    owns_shared_resources: bool = True
    history_runtimes: tuple[AuxiliaryRuntimeResource, ...] = ()

    @cached_property
    def app(self) -> ApplicationT:
        return self.create_app()

    @property
    def profile_id(self) -> ScoringProfileId:
        return self.strategy.scoring_profile

    def _application_resources(self) -> ApplicationResources:
        return ApplicationResources(
            self.supervisor,
            self.source_lanes,
            self.data_pool,
            self.quote_pool,
            self.market_quote_pool,
            self.minute_pool,
            (*((self.workers.http_executor,) if self.owns_shared_resources else ()),
             self.long_runtime, *self.history_runtimes, *((self.eligibility, self.input_preloader) if self.owns_shared_resources else ())),
            self.market_cache,
            self.budget,
            self.owns_shared_resources,
        )

    def initialize(self) -> None:
        self.supervisor.initialize()

    def start(self) -> bool:
        return StartApplicationResources(
            self._application_resources(), timeout_seconds=self.settings.pipeline.shutdown_timeout_seconds
        )

    def stop(self, *, deadline: ShutdownDeadline | None = None) -> ShutdownReport:
        shared = deadline or ShutdownDeadline.start(self.settings.pipeline.shutdown_timeout_seconds)
        self.request_stop(deadline=shared)
        return StopApplicationResources(self._application_resources(), deadline=shared)

    def request_stop(self, *, deadline: ShutdownDeadline) -> None:
        for runtime in self.history_runtimes:
            runtime.stop(wait=False, deadline=deadline)
        self.market_data.history.cancel_outcome_reads()
        self.input_preloader.stop(wait=False, deadline=deadline)


__all__ = ["ApplicationSystem", "RuntimeWorkerResources"]
