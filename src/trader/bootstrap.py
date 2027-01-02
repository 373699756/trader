"""Unique composition root for the current application."""

from __future__ import annotations

import random
import threading
import time
from collections.abc import Callable
from contextlib import ExitStack
from dataclasses import replace
from datetime import date, datetime
from functools import partial
from pathlib import Path
from typing import TYPE_CHECKING
from uuid import uuid4

from flask import Flask

from trader.download.application.company_exclusions import PublishCompanyExclusions
from trader.download.application.download_history import DownloadHistoryUseCase
from trader.download.application.history_ports import HistorySyncDependencies
from trader.download.application import prepare_reference
from trader.download.application.read_published_history import ReadPublishedHistoryUseCase
from trader.download.application.sync_data import SyncData, SyncResult, SyncTarget
from trader.download.domain import company_events, company_evidence
from trader.download.domain.company_sync import CompanySyncRoundResult, CompanySyncRoundScope
from trader.download.domain.current_industry import CurrentIndustrySnapshot, IndustryRefreshSchedule
from trader.download.domain.history_maintenance import HistoryMaintenanceStatus
from trader.download.domain import history_sync
from trader.download.domain.prepared_reference import PreparedReference
from trader.download.domain.price_review import PriceReviewBudgetPort
from trader.download.domain.security_master import ListedSecurity
from trader.download.entrypoints import company_evidence_progress
from trader.download.entrypoints.history_sync_progress import StderrHistorySyncProgress
from trader.download.entrypoints.reference_preparation_progress import ReferencePreparationProgress
from trader.download.entrypoints.sync_progress import SyncProgress
from trader.download.infra import company_facts_reader, download_settings
from trader.download.infra.akshare_calendar import FetchAkshareCalendar
from trader.download.infra.baostock_sync_supplier import BaoStockHistorySupplier, BaoStockRequestPolicy
from trader.download.infra.cninfo_headers import CninfoIndustryHeaders
from trader.download.infra.cninfo_industry import CninfoIndustryClient
from trader.download.infra.company_document_files import CompanyDocumentFiles
from trader.download.infra.company_facts_index import SQLiteCompanyFactsIndex
from trader.download.infra.company_recheck import CompanyRecheck
from trader.download.infra.current_industry_publication import CurrentIndustryCache, CurrentIndustryPublication
from trader.download.infra.download_settings import LoadDownloadFailureConfiguration, LoadHistorySyncConfiguration
from trader.download.infra.exchange_security_master import FetchSseListings, FetchSzseListings
from trader.download.infra.exchange_security_universe import LoadCurrentAShareUniverse
from trader.download.infra.history_control_index import HistoryControlIndex
from trader.download.infra.history_download_index import HistoryDownloadIndex
from trader.download.infra.history_st_source import HistoryStNameSource
from trader.download.infra.history_supplier_router import HistorySupplierRouter
from trader.download.infra.history_sync_io import HistorySyncIo, HistorySyncResources
from trader.download.infra.published_history_snapshot import HddHistoryReadAhead, SQLitePublishedHistorySnapshot
from trader.download.infra.reference_index import SQLiteReferenceIndex
from trader.download.infra.share_industry import ShareIndustry
from trader.download.infra.share_inputs import PublishedShareInputs, ShareExclusions
from trader.download.infra.sync_database_failure import AdaptSyncDatabaseFailures
from trader.download.infra.sync_projection_export import SyncProjectionExport
from trader.download.infra.tencent_qfq_supplier import (
    TencentQfqDependencies,
    TencentQfqOptions,
    TencentQfqSupplier,
    TencentSessionPool,
)
from trader.download.infra.tencent_request_budget import TencentRequestBudget
from trader.download.infra.terminal_progress import TerminalDownloadProgress
from trader.entrypoints.configuration_report import LoadConfigurationReport, ValidatedConfiguration
from trader.http_api.route_services import ProfiledWebServices, UnifiedWebServices, WebApiConfig
from trader.infra.cache import BoundedLruCache
from trader.infra.cache_contracts import CanonicalJsonBytes
from trader.infra.clock.shanghai import ShanghaiClock
from trader.infra.clock.utc import UtcNow as _utc_now
from trader.infra.disk_probe import DiskProbe
from trader.infra.disk_runtime import ConfigureDisk
from trader.infra.disk_types import DiskMedium
from trader.infra.http_contracts import HttpAttempt, HttpRequest, HttpResponse, HttpTransport
from trader.infra.http_transport import HttpRequestScope, RequestsHttpTransport
from trader.infra.isolated_call import RunIsolatedCall
from trader.infra.isolated_http import IsolatedHttpExecutor
from trader.infra.openai.access import LoadLocalAccess
from trader.infra.openai.budget import OpenAIBudget
from trader.infra.openai.client import OpenAIClient
from trader.infra.process_lock import ProcessLock
from trader.infra.settings import LoadRuntimeSettings, RuntimeSettings
from trader.infra.settings.models import ExecutorSettings, PriorityExecutorSettings
from trader.infra.shutdown import ShutdownBudget
from trader.infra.sqlite_policy import SQLiteIoPolicy
from trader.infra.sqlite_verification_cache import SQLiteVerificationCache
from trader.infra.workers import BoundedExecutor, InjectedExecutor, WorkerScope
from trader.recommendation.application.d25_outcome_settlement import D25OutcomeSettlementService
from trader.recommendation.application.history_quotes import HistoryQuotes
from trader.recommendation.application.long_runtime import LongRuntime, LongRuntimeDependencies
from trader.recommendation.application.outcome_settlement import OutcomeSettlementAdapter, OutcomeSettlementService
from trader.recommendation.application.pipeline.candidate_pool.candidate_pool_service import CandidateFilteringService
from trader.recommendation.application.pipeline.data_source import source_router
from trader.recommendation.application.pipeline.downside_action.downside_protection import RiskControlService
from trader.recommendation.application.pipeline.final_selection.grouped_ranking import RankingSelectionService
from trader.recommendation.application.pipeline.freeze_publish import freeze_coordinator, history_views, read_only_queries
from trader.recommendation.application.pipeline.freeze_publish.draft_index import UnifiedFreezeDraftIndex
from trader.recommendation.application.pipeline.freeze_publish.event_stream import UnifiedFreezeEventStream
from trader.recommendation.application.pipeline.freeze_publish.freeze_events import FreezeObservation
from trader.recommendation.application.pipeline.freeze_publish.freeze_observers import AsyncFreezeObserver
from trader.recommendation.application.pipeline.freeze_publish.profile_ranking import ProfileRankings
from trader.recommendation.application.pipeline.freeze_publish.publication_io import PublicationIoTracker
from trader.recommendation.application.pipeline.freeze_publish.runtime_adapters import DeepSeekAdapter, FreezeAdapter
from trader.recommendation.application.pipeline.freeze_publish.snapshot_publisher import UnifiedFreezeIndex
from trader.recommendation.application.pipeline.local_score import local_freeze_builder
from trader.recommendation.application.pipeline.local_score.base_scoring import LocalScoringService
from trader.recommendation.application.pipeline.local_score.model_capability import ReadModelOverview
from trader.recommendation.application.pipeline.score_merge.score_fusion import ScoreFusionService
from trader.recommendation.application.pipeline.static_market.static_market_cache import StaticMarketCache
from trader.recommendation.application.pipeline.static_market.static_pipeline import StaticMarketPipeline
from trader.recommendation.application.quote_population import ReadQuotePopulation
from trader.recommendation.application.runtime import market_research, market_selection, selection_originals
from trader.recommendation.application.runtime import supervisor as runtime_supervisor
from trader.recommendation.application.runtime.cadence import CadencePlanner, PipelineTask
from trader.recommendation.application.runtime.latency import LatencyWaterfall
from trader.recommendation.application.runtime.news import NewsRunner
from trader.recommendation.application.runtime.recommendation_round import RecommendationRounds
from trader.recommendation.application.runtime.run_scope import RecommendationRunScope
from trader.recommendation.application.runtime.runtime_dependencies import RuntimeDependencies
from trader.recommendation.application.runtime.scheduler_runtime import SchedulerRuntime
from trader.recommendation.application.runtime.source_lanes import SourceLaneScheduler
from trader.recommendation.application.tomorrow_outcome_settlement import TomorrowOutcomeSettlementService
from trader.recommendation.domain.evidence.hotspots import HOTSPOT_SOURCE_DOMAINS, NewsContext
from trader.recommendation.domain.publication.models import Strategy
from trader.recommendation.domain.scoring import profile_selection
from trader.recommendation.domain.scoring.profile_identity import ScoringProfileId
from trader.recommendation.infra import policy_settings
from trader.recommendation.infra.deepseek.cache import BuildSharedReviewCacheIdentity, ReviewCache
from trader.recommendation.infra.deepseek.completion_client_contract import DisabledDeepSeekClient
from trader.recommendation.infra.deepseek.reviewer import DeepSeekReviewer
from trader.recommendation.infra.market_data import gpt_selection, market_feature_service, seat_review
from trader.recommendation.infra.market_data.candidate_quote_cache import QuoteCache, QuoteCacheDependencies
from trader.recommendation.infra.market_data.company_eligibility import CompanyEligibility
from trader.recommendation.infra.market_data.gateway import MarketDataGateway
from trader.recommendation.infra.market_data.hotspot_news import LiveNewsContext, SolNewsSource
from trader.recommendation.infra.market_data.intraday_loader import IntradayLoader
from trader.recommendation.infra.market_data.long_review import LongReviewSource
from trader.recommendation.infra.market_data.market_data_health import MarketDataHealth, MarketDataHealthDependencies
from trader.recommendation.infra.market_data.profile_ranking import AstraRanking
from trader.recommendation.infra.market_data.selection_financials import PublishedSelectionFinancials
from trader.recommendation.infra.market_data.selection_risk import PublishedSelectionRisk
from trader.recommendation.infra.market_data.market_task_runner import MarketTaskRunner
from trader.recommendation.infra.market_data.providers.eastmoney import EastmoneyClient
from trader.recommendation.infra.market_data.providers.sina import SinaClient
from trader.recommendation.infra.market_data.providers.tencent import TencentClient, TencentFullMarketSource
from trader.recommendation.infra.market_data.published_company_research import PublishedCompanyResearch
from trader.recommendation.infra.market_data.published_history_cache import PublishedHistoryCache
from trader.recommendation.infra.market_data.published_references import PublishedReferences
from trader.recommendation.infra.market_data.shared_history_projection import SharedHistoryProjection
from trader.recommendation.infra.market_data.trading_calendar import ChinaTradingCalendar
from trader.recommendation.infra.normalization.features import FeatureBuilder
from trader.recommendation.infra.persistence.freeze_records import ReportSettlementHistory
from trader.recommendation.infra.persistence.freeze_trace_index import ResearchTraceLimits, SQLiteFreezeTraceIndex
from trader.recommendation.infra.persistence.hotspot_journal import SQLiteHotspotJournal
from trader.recommendation.infra.persistence.outcome_evidence_index import SQLiteOutcomeEvidenceIndex
from trader.recommendation.infra.persistence.profile_ranking import SQLiteProfileRankings
from trader.recommendation.infra.persistence.selection_journal import SQLiteSelectionJournal
from trader.recommendation.infra.runtime import composition_inputs, startup_readiness
from trader.recommendation.infra.runtime.application_system import ApplicationSystem, RuntimeWorkerResources
from trader.recommendation.infra.runtime.initialization import FixedCacheTtl as _fixed_cache_ttl
from trader.recommendation.infra.runtime.initialization import RegisterProfileInputs, StartupInitializers
from trader.recommendation.infra.runtime.profiled_application import ProfiledApplicationSystem
from trader.recommendation.infra.runtime.publication_persistence import BuildPublicationPersistence
from trader.recommendation.infra.scoring import profile_factory
from trader.recommendation.infra.scoring.profile_factory import LoadProductionD25Profile, ScoringModelsUnavailableError
from trader.recommendation.infra.settings.company import LoadCompanyScoringPolicy
from trader.recommendation.infra.settings.history_quotes import LoadHistoryQuoteSettings
from trader.recommendation.infra.settings import loading as strategy_settings
from trader.recommendation.infra.settings.loading import LoadPredictionTargets, LoadStrategySettings
from trader.recommendation.infra.status_projection import RuntimeStatus as _runtime_status
from trader.training.application.research_audit import PrepareResearchAuditFactory
from trader.training.application.research_runtime import ResearchRuntime
from trader.training.domain.training_reminder import TrainingReminderStatus
from trader.training.domain.v1.learned_rank import V1TrainingSettings
from trader.training.infra.history.history_training_due import PublishedTrainingState
from trader.training.infra.history.history_training_expectation import HistoryTrainingExpectationReader
from trader.training.infra.history.profile_inspection import StartupProfileInspections
from trader.training.infra.history.training_reminder_status import ReadTrainingReminderStatus
from trader.training.infra.resource_settings import LoadTrainingResourceSettings
from trader.training.infra import training_settings as training_config
from trader.web import CreateApp

if TYPE_CHECKING:
    from trader.download.application.company_supplement import CompanySupplementResult
    from trader.training.application.research_commands import ResearchEvidenceCommand, ResearchEvidenceResult
    from trader.training.entrypoints.report_output import TrainingReportOutput

_QUOTE_HTTP_FACTORY = partial(RequestsHttpTransport, prefer_ipv4=True)


def OpenExternalHttp(
    *,
    observe: Callable[[HttpAttempt], None] | None = None,
    authorize: Callable[[HttpRequest], None] | None = None,
    deadline_limit: float | None = None,
    inspect_response: Callable[[HttpRequest, HttpResponse], None] | None = None,
    identity_content_encodings: tuple[str, ...] = (),
    execute_request: Callable[[HttpRequest], HttpResponse] | None = None,
) -> HttpTransport:
    return RequestsHttpTransport(
        observe=observe, inspect_response=inspect_response, identity_content_encodings=identity_content_encodings,
        execute_request=execute_request, authorize=authorize, deadline_limit=deadline_limit,
    )


def BuildOpenAIClient(settings: RuntimeSettings, cancel_requested: Callable[[], bool]) -> OpenAIClient:
    ledger = OpenAIBudget(settings.data_paths.openai, ShanghaiClock(_utc_now).now)
    gpt = settings.gpt
    access = LoadLocalAccess(ledger, gpt.api_key, gpt.timeout_seconds) if gpt.enabled and gpt.api_key else None
    transport = partial(RequestsHttpTransport, loopback_proxy_port=access.proxy_port) if access else OpenExternalHttp
    return OpenAIClient(
        gpt, ledger, transport, authorize=lambda: access.grant if access and access.active(ledger.clock()) else None,
        cancel_requested=cancel_requested, local_access=access,
        monotonic=time.monotonic, sleep=time.sleep, jitter=random.random,
    )


def BuildNewsRunner(
    settings: RuntimeSettings, context: Callable[[], NewsContext] | None, is_trading_day: Callable[[date], bool],
    cancel_requested: Callable[[], bool], *, now: Callable[[], datetime] = _utc_now,
    client: OpenAIClient | None = None,
) -> NewsRunner:
    if client is None:
        client = BuildOpenAIClient(settings, cancel_requested)
    return NewsRunner(
        policy_settings.BuildGptDayPolicy(settings.gpt_schedule),
        SQLiteHotspotJournal(settings.data_paths.root / "hotspots.sqlite3"),
        SolNewsSource(client, HOTSPOT_SOURCE_DOMAINS),
        context, ShanghaiClock(now).now, time.monotonic, is_trading_day,
        is_primary=client.active, enabled=settings.gpt.enabled,
    )


def BuildPerformanceExecutor(workers: int) -> BoundedExecutor:
    return BoundedExecutor(worker_count=workers, queue_capacity=workers, thread_name_prefix="performance-models")


def BuildHttpExecutor(workers: int) -> IsolatedHttpExecutor:
    return IsolatedHttpExecutor(worker_count=workers, transport_factory=_QUOTE_HTTP_FACTORY)


def CreateSyncProgress(started_at: float | None = None) -> SyncProgress:
    return SyncProgress(TerminalDownloadProgress(), time.monotonic, started_at=started_at)


def PrepareRuntimeDisk(
    settings: RuntimeSettings, *, choose: bool = False, report: bool = True,
    report_line: Callable[[str], None] | None = None,
) -> RuntimeSettings:
    return ConfigureDisk(settings, choose=choose, report=report, report_line=report_line)


def BuildSQLitePolicy(settings: RuntimeSettings) -> SQLiteIoPolicy:
    """Resolve the configured data medium once at composition; unknown uses conservative HDD policy."""
    medium = settings.disk_medium or DiskProbe().inspect(settings.data_paths.root).kind
    return settings.sqlite_policy.for_medium("hdd" if medium == "unknown" else medium)


def ExecuteSync(
    config_path: Path, target: SyncTarget, *, cancel_requested: Callable[[], bool] = lambda: False,
    report: SyncProgress | None = None, backfill_announcements: bool = False,
) -> SyncResult:
    if backfill_announcements and target != "company":
        raise ValueError("annual_announcement_backfill_requires_company")
    settings = LoadRuntimeSettings(config_path)
    sqlite_policy = BuildSQLitePolicy(settings)
    file_verification = SQLiteVerificationCache(settings.runtime_dir / "sqlite-verification")
    paths = settings.data_paths
    clock = ShanghaiClock(_utc_now)
    report = report or CreateSyncProgress()
    progress = ReferencePreparationProgress(report)
    history_progress = StderrHistorySyncProgress(report=report)
    def sync_history(reference: PreparedReference) -> HistoryMaintenanceStatus:
        configuration = LoadHistorySyncConfiguration(settings.project_root, paths)
        return history_progress.run(partial(
                ExecuteHistoryDownload, configuration, blacklist_codes=strategy_settings.LoadBlacklistCodes(settings.strategy_config_path),
                shutdown_timeout_seconds=settings.pipeline.shutdown_timeout_seconds,
                reference=reference, progress=history_progress, clock=lambda: reference.checked_at,
                cancel_requested=cancel_requested, disk_medium=settings.disk_medium,
                price_review_budget=TencentRequestBudget(configuration.price_review),
                sqlite_policy=sqlite_policy, verification_cache=file_verification,
        ))

    policy = LoadCompanyScoringPolicy(settings.strategy_config_path) if target != "history" else None
    export = SyncProjectionExport(
        paths, sqlite_policy, policy.events, policy.enabled, clock.now, time.monotonic, cancel_requested,
    ) if policy else None

    def sync_company(reference: PreparedReference) -> CompanySyncRoundResult:
        codes = tuple(item.code for item in reference.eligible_universe)
        if export and not backfill_announcements and export.reviews.path.is_file():
            approval = OpenAIBudget(paths.openai, clock.now).approval()
            if approval:
                transport = partial(RequestsHttpTransport, loopback_proxy_port=approval.access.proxy_port)
                CompanyRecheck(export, transport, time.sleep).retry_pending(frozenset(codes))
        return report.run("company", lambda: ExecuteCompanySync(
            settings, CompanySyncRoundScope(codes, clock.now()),
            cancel_requested=cancel_requested, report=report, latest_only=not backfill_announcements,
        ))

    return SyncData(
        prepare=AdaptSyncDatabaseFailures(lambda: report.run("参考", lambda: _prepare_reference(
            paths.reference, clock.now(), progress,
            cancel_requested=cancel_requested,
            refresh_industry=target != "company",
            industry_refresh=download_settings.LoadIndustryRefreshSchedule(settings.project_root),
            shutdown_timeout_seconds=settings.pipeline.shutdown_timeout_seconds, sqlite_policy=sqlite_policy, disk_medium=settings.disk_medium,
        ))),
        history=AdaptSyncDatabaseFailures(sync_history),
        company=AdaptSyncDatabaseFailures(sync_company),
        cancelled=cancel_requested,
        failures=report.report_failure,
        export=AdaptSyncDatabaseFailures(export.export) if export else None,
    ).execute(target)


def ValidateSyncConfiguration(settings: RuntimeSettings, target: SyncTarget) -> None:
    download_settings.LoadIndustryRefreshSchedule(settings.project_root)
    if target in ("all", "history"):
        LoadHistorySyncConfiguration(settings.project_root, settings.data_paths)
        strategy_settings.LoadBlacklistCodes(settings.strategy_config_path)
    if target in ("all", "company"):
        download_settings.LoadCompanySyncConfiguration(settings.project_root)
        LoadCompanyScoringPolicy(settings.strategy_config_path)


def CreateCompanyEligibilityReader(path: Path, event_policy: company_events.CompanyEventPolicy, *, sqlite_policy: SQLiteIoPolicy) -> CompanyEligibility:
    return CompanyEligibility(
        PublishCompanyExclusions(SQLiteCompanyFactsIndex(path, event_policy=event_policy, sqlite_policy=sqlite_policy)),
        read_only=True,
    )


def _prepare_reference(
    reference_root: Path,
    observed_at: datetime,
    progress: ReferencePreparationProgress | None,
    *,
    cancel_requested: Callable[[], bool],
    shutdown_timeout_seconds: float, sqlite_policy: SQLiteIoPolicy, disk_medium: DiskMedium | None = None,
    refresh_industry: bool = True,
    industry_refresh: IndustryRefreshSchedule = IndustryRefreshSchedule(),
) -> PreparedReference:
    if cancel_requested():
        raise RuntimeError("reference_preparation_cancelled")
    report = progress.report_preparation if progress is not None else None
    universe = LoadCurrentAShareUniverse(
        partial(FetchSseListings, get=HttpRequestScope(OpenExternalHttp).get), partial(FetchSzseListings, get=HttpRequestScope(OpenExternalHttp).get), 15.0, report=report, source_label="上交所/深交所",
    )
    workers = BoundedExecutor(worker_count=8, queue_capacity=0, thread_name_prefix="risk-st-check")
    with ExitStack() as resources, WorkerScope((workers,), timeout_seconds=shutdown_timeout_seconds):
        sessions = TencentSessionPool(tuple(resources.enter_context(OpenExternalHttp()) for _ in range(8)))
        publication = SQLiteReferenceIndex(reference_root / "company_st.sqlite3", sqlite_policy=sqlite_policy)
        source = HistoryStNameSource(
            publication,
            sessions.borrow,
            workers,
            lambda: cancel_requested() or not workers.is_running(),
            report=progress.report_st if progress is not None else None,
            check_report_path=reference_root / "company_st_check.json",
        )
        calendar = partial(
            FetchAkshareCalendar, 30.0, observed_on=observed_at.date(),
            execute=partial(RunIsolatedCall, cancel_requested=cancel_requested), report=report,
        )
        industry_clock = ShanghaiClock(_utc_now).now
        industry_path = reference_root / "industry.sqlite3"
        industries: Callable[[datetime, tuple[ListedSecurity, ...], tuple[date, ...]], tuple[prepare_reference.IndustryVersionPort, ...]]
        if refresh_industry:
            industries = CurrentIndustryPublication(
                industry_path,
                CninfoIndustryClient(
                    resources.enter_context(OpenExternalHttp(identity_content_encodings=("normal",))),
                    request_headers=lambda: CninfoIndustryHeaders(industry_clock()),
                ),
                sqlite_policy=sqlite_policy, cancel_requested=cancel_requested, clock=industry_clock, report=report,
                source_batch_rows=64 if DiskProbe(disk_medium).inspect(reference_root).kind == "hdd" else 1,
                schedule=industry_refresh,
            ).fetch
        else:
            industries = partial(
                CurrentIndustryCache(industry_path, sqlite_policy=sqlite_policy).valid_rows,
                schedule=industry_refresh, cancel_requested=cancel_requested, clock=industry_clock,
            )
        dependencies = prepare_reference.ReferencePreparationDependencies(
            source.fetch,
            partial(publication.calendar, observed_at.date(), fetch=calendar,
                    progress=progress.report_calendar if progress is not None else None, source="新浪/Akshare"),
            industries,
            partial(publication.publish, completion_clock=industry_clock),
            cancel_requested,
            sources=prepare_reference.ReferencePreparationSources("新浪/交易所", "新浪/Akshare", "巨潮" if refresh_industry else "本地行业发布"),
        )
        return prepare_reference.PrepareReference(universe, observed_at, dependencies, report=report)


def ReadIndustrySnapshot(root: Path, observed_at: datetime, sqlite_policy: SQLiteIoPolicy) -> CurrentIndustrySnapshot:
    """Read one current industry publication for explicit offline consumers."""
    return CurrentIndustryCache(root / "industry.sqlite3", sqlite_policy=sqlite_policy).read_fresh_snapshot(observed_at)


def ExecuteSelectedTraining(
    runtime: RuntimeSettings,
    scoring_profiles: tuple[ScoringProfileId, ...],
    *,
    strategy: Strategy | None = None,
    history_root: Path | None = None, training_root: Path | None = None, started_at: float | None = None,
    industry_snapshot: CurrentIndustrySnapshot | None = None, terminal_columns: int | None = None,
    report_output: TrainingReportOutput | None = None,
) -> int:
    """Compose offline training resources, also used by isolated diagnostics."""
    from trader.training.entrypoints.commands import ConfigureTrainingResources
    from trader.training.infra.cpu_admission import AvailableTrainingCpus, TrainingCpuBudget

    scoring_profiles = profile_selection.ParseProfileSelection(",".join(scoring_profiles))
    prediction_targets = LoadPredictionTargets(runtime.strategy_config_path)
    medium = runtime.disk_medium or DiskProbe().inspect(runtime.data_paths.root).kind
    resources = LoadTrainingResourceSettings(runtime.project_root, medium)
    cpu_budget = TrainingCpuBudget(AvailableTrainingCpus(), resources.cpu)
    ConfigureTrainingResources(cpu_budget.native_threads)

    from trader.training.entrypoints.selected_training import RunSelectedTraining
    from trader.training.infra.history.read_ahead import PrefetchTrainingHistory
    from trader.training.infra.memory_admission import FittingMemoryCapacity, TrainingMemoryBudget
    from trader.training.infra.selected_training import ResolveTrainingLocations, SelectedTrainingAdapter
    from trader.training.infra.tomorrow.training import TrainTomorrowProbability

    if history_root is not None or training_root is not None:
        ConfigureDisk(runtime, additional_paths=tuple(path for path in (history_root, training_root) if path))
    memory_budget = TrainingMemoryBudget(FittingMemoryCapacity(resources.memory))
    sqlite_policy = BuildSQLitePolicy(runtime)
    industry_reader = (ShareIndustry(runtime.data_paths.share).read
                       if industry_snapshot is None else lambda _as_of: industry_snapshot)
    production = history_root is None and training_root is None and industry_snapshot is None
    return RunSelectedTraining(
        runtime, scoring_profiles,
        strategy=strategy,
        executor=BoundedExecutor(
            worker_count=len(scoring_profiles), queue_capacity=0, thread_name_prefix="profile-training"
        ),
        memory_admission=memory_budget, cpu_budget=cpu_budget,
        fanout_settings=resources.fanout, sample_settings=resources.samples,
        paths=ResolveTrainingLocations(runtime.data_paths, history_root, training_root), sqlite_policy=sqlite_policy,
        prepare_training=partial(SelectedTrainingAdapter, sqlite_policy=sqlite_policy,
                                 share_root=runtime.data_paths.share if production else None,
                                 load_industry_snapshot=industry_reader, clock=ShanghaiClock(_utc_now).now,
                                 prediction_targets=prediction_targets,
                                 prefetch_history=partial(PrefetchTrainingHistory, resources.memory) if medium == "hdd" else None,
                                 train_tomorrow=partial(
                                     TrainTomorrowProbability, reuse_sequence_steps=resources.samples.reuse_window_state,
                                 )),
        load_expectation=HistoryTrainingExpectationReader(
            industry_reader, partial(training_config.LoadD25TrainingSettings, runtime.project_root), lambda: cpu_budget.profile_threads,
        ).read,
        memory_capacity_bytes=memory_budget.capacity_bytes, started_at=started_at, terminal_columns=terminal_columns, report_output=report_output,
    )


def ValidateConfiguration(runtime: RuntimeSettings, profile: ScoringProfileId | None) -> ValidatedConfiguration:
    root = runtime.project_root
    download_settings.LoadIndustryRefreshSchedule(root)
    return LoadConfigurationReport(
        runtime=runtime,
        strategy=LoadStrategySettings(runtime.strategy_config_path, scoring_profile=profile),
        watchlist_version=strategy_settings.LoadLongWatchlist(runtime.long_watchlist_path).watchlist_version,
        download=LoadHistorySyncConfiguration(root, runtime.data_paths),
        download_failure=LoadDownloadFailureConfiguration(root),
    )


def ExecuteTrainingReminderStatus(settings: RuntimeSettings) -> TrainingReminderStatus:
    return ReadTrainingReminderStatus(settings.data_paths.history, ShanghaiClock(_utc_now).now(), maintenance_path=settings.data_paths.training_maintenance, sqlite_policy=BuildSQLitePolicy(settings))


def ExecuteHistorySync(
    configuration: history_sync.HistorySyncConfiguration,
    supplier: history_sync.HistoryTwoStageSupplierPort,
    *,
    sqlite_policy: SQLiteIoPolicy,
    resources: HistorySyncResources | None = None,
    clock: Callable[[], datetime] | None = None,
    cancel_requested: Callable[[], bool] | None = None,
    progress: history_sync.HistorySyncProgressPort | None = None,
) -> HistoryMaintenanceStatus:
    if resources is None:
        resources = HistorySyncResources()
    observed_at = ShanghaiClock(clock or _utc_now).now()
    cancel = cancel_requested or (lambda: False)
    control = HistoryControlIndex(
        configuration.history_root / "catalog.sqlite3",
        reference_path=configuration.reference_root / "company_st.sqlite3", sqlite_policy=sqlite_policy, verification_cache=resources.verification_cache,
    )
    tasks = HistoryDownloadIndex(configuration.history_root / "catalog.sqlite3", sqlite_policy=sqlite_policy)
    io = HistorySyncIo(
        configuration, supplier, cancel, progress,
        resources.worker_pool or InjectedExecutor(None), resources.writer_pool or InjectedExecutor(None),
        control, tasks, resources, sqlite_policy=sqlite_policy,
    )
    return DownloadHistoryUseCase(
        configuration, supplier, observed_at, cancel, progress,
        HistorySyncDependencies(io, control, tasks, io), resources.price_review_budget,
    ).execute()


def ExecuteHistoryDownload(
    configuration: history_sync.HistorySyncConfiguration,
    *,
    shutdown_timeout_seconds: float,
    blacklist_codes: frozenset[str] = frozenset(),
    reference: PreparedReference | None = None,
    industry_refresh: IndustryRefreshSchedule = IndustryRefreshSchedule(),
    progress: history_sync.HistorySyncProgressPort | None = None,
    clock: Callable[[], datetime] | None = None,
    cancel_requested: Callable[[], bool] = lambda: False,
    disk_medium: DiskMedium | None = None,
    sqlite_policy: SQLiteIoPolicy,
    price_review_budget: PriceReviewBudgetPort | None = None,
    verification_cache: SQLiteVerificationCache | None = None,
) -> HistoryMaintenanceStatus:
    disk_kind = DiskProbe(disk_medium).inspect(configuration.history_root).kind
    if reference is None:
        reference = _prepare_reference(
            configuration.reference_root,
            ShanghaiClock(clock or _utc_now).now(),
            None,
            industry_refresh=industry_refresh,
            cancel_requested=cancel_requested,
            shutdown_timeout_seconds=shutdown_timeout_seconds, sqlite_policy=sqlite_policy, disk_medium=disk_medium,
        )
    history_pool = BoundedExecutor(
        worker_count=configuration.history_workers, queue_capacity=0, thread_name_prefix="history-download"
    )
    history_writer = BoundedExecutor(worker_count=1, queue_capacity=0, thread_name_prefix="history-writer")
    shutdown_budget = ShutdownBudget(shutdown_timeout_seconds)
    with ExitStack() as http_resources, WorkerScope(
        (history_pool, history_writer), timeout_seconds=shutdown_timeout_seconds,
        shutdown_deadline=shutdown_budget.begin,
    ):
        with BaoStockHistorySupplier(configuration, progress=progress, cancel_requested=cancel_requested,
                                     vendor_lock=ProcessLock(configuration.reference_root / "baostock.lock", label="BaoStock"),
                                     price_total_seconds=configuration.supplier_timeout_seconds,
                                     price_policy=BaoStockRequestPolicy(
                                         configuration.supplier_timeout_seconds, configuration.supplier_retries
                                     )) as baseline:
            sessions = tuple(http_resources.enter_context(OpenExternalHttp()) for _index in range(configuration.history_workers))
            http_pool = TencentSessionPool(sessions)
            prices = TencentQfqSupplier(
                TencentQfqDependencies(
                    http_pool.borrow, lambda _as_of: reference.eligible_universe,
                    cancel_requested, reference.calendar, progress=progress,
                ),
                TencentQfqOptions(
                    timeout_seconds=configuration.tencent_timeout_seconds,
                    retries=configuration.tencent_retries,
                ),
            )
            return ExecuteHistorySync(
                configuration,
                HistorySupplierRouter(baseline, prices, reference, blacklist_codes=blacklist_codes, cancel_requested=cancel_requested),
                clock=clock, progress=progress, cancel_requested=cancel_requested, sqlite_policy=sqlite_policy,
                resources=HistorySyncResources(
                    history_pool, history_writer, disk_kind=disk_kind,
                    price_review_budget=price_review_budget if price_review_budget is not None else TencentRequestBudget(configuration.price_review),
                    shutdown=shutdown_budget, verification_cache=verification_cache,
                ),
            )


def ExecuteResearchEvidence(
    command: ResearchEvidenceCommand, *, config_dir: Path, strategy_config_path: Path,
    sqlite_policy: SQLiteIoPolicy, cancel_requested: Callable[[], bool],
) -> ResearchEvidenceResult:
    """Lazily assemble one offline research use case; never build the server runtime."""
    from trader.training.application import daily_predictions, research_commands
    from trader.training.infra.memory_admission import FittingMemoryCapacity, TrainingMemoryBudget
    from trader.training.infra.research import (
        command_evidence,
        company_capture,
        daily_company_evidence,
        prediction_journal,
    )
    from trader.training.infra.research.baseline_training import ReadBaselineTraining
    from trader.training.infra.research_settings import LoadResearchPlan

    now = ShanghaiClock(_utc_now).now
    if isinstance(command, research_commands.DailyPredictionCommand):
        daily_source = daily_company_evidence.DailyCompanyEvidence(
            command.data_root, command.candidate, config_dir, history_root=command.history_root,
            sqlite_policy=sqlite_policy, now=now, monotonic=time.monotonic, cancel_requested=cancel_requested,
        )
        journal = prediction_journal.PredictionJournal(command.output_dir, now, LoadPredictionTargets)
        return daily_predictions.RunDailyPredictions(daily_source, journal, now=now, cancel_requested=cancel_requested)

    if isinstance(command, research_commands.CompanyCaptureCommand):
        return company_capture.CaptureCompanyInputs(command, config_dir, sqlite_policy, now, time.monotonic, cancel_requested)
    if isinstance(command, (research_commands.DailyStudyCommand, research_commands.ReturnStudyCommand)):
        from trader.training.application.daily_study import DailyStudyNeedsIndustry, ExecuteDailyStudy
        from trader.training.infra.implementation_identity import TrainingImplementationIdentity
        from trader.training.infra.research import study_fit, study_history, study_scoring
        plan = LoadResearchPlan(config_dir, strategy_config_path)
        budget = TrainingMemoryBudget(FittingMemoryCapacity(LoadTrainingResourceSettings(config_dir.parent, "unknown").memory))
        history = study_history.StudyHistory(
            command.evidence_dir, sqlite_policy=sqlite_policy, cancel_requested=cancel_requested,
            company_policy=LoadCompanyScoringPolicy(strategy_config_path).events,
            current_industry_at=now() if (
                isinstance(command, research_commands.DailyStudyCommand) and DailyStudyNeedsIndustry(command, plan)
            ) else None,
        )
        if isinstance(command, research_commands.ReturnStudyCommand):
            from trader.training.infra.research.return_evaluation import EvaluatePublishedReturns

            return EvaluatePublishedReturns(
                command, plan, history, budget, settings=study_scoring.LoadStudyFittingSettings(config_dir.parent, plan),
                implementation_hash=TrainingImplementationIdentity(), cancel_requested=cancel_requested,
            )
        runner = study_fit.StudyFitRunner(
            history,
            budget,
            settings=study_scoring.LoadStudyFittingSettings(config_dir.parent, plan),
            monotonic=time.monotonic,
            cpu_time=time.process_time,
        )
        return ExecuteDailyStudy(
            command, plan, history, runner, capacity_bytes=budget.capacity_bytes,
            implementation_hash=TrainingImplementationIdentity(), monotonic=time.monotonic, cancel_requested=cancel_requested,
            diagnostics=ReadBaselineTraining(command.diagnostics, plan.prediction_targets) if command.diagnostics else None,
        )
    if isinstance(command, research_commands.BaselineCommand):
        from trader.training.application.research_baseline import ExecuteResearchBaseline
        from trader.training.infra.research.baseline_freezes import BaselineFreezeReader
        targets = LoadPredictionTargets(strategy_config_path)
        training = ReadBaselineTraining(command.diagnostics, targets) if command.diagnostics is not None else None
        evidence = BaselineFreezeReader(command.evidence_dir, sqlite_policy=sqlite_policy)
        return ExecuteResearchBaseline(evidence, targets, training, command.dates, cancel_requested=cancel_requested)
    if isinstance(command, research_commands.CompanyReplayCommand):
        from trader.training.application.company_replay import ExecuteReplayCommand
        from trader.training.infra.research.company_replay_evidence import CompanyReplayEvidenceReader
        return ExecuteReplayCommand(
            CompanyReplayEvidenceReader(command.evidence_dir, sqlite_policy=sqlite_policy, cancel_requested=cancel_requested),
            LoadPredictionTargets(strategy_config_path), command, now=now,
        )
    if isinstance(command, research_commands.SelectionCommand):
        from trader.training.application.selection_execution import ExecuteSelectionResearch
        from trader.training.infra.research.selection_evidence import SelectionEvidenceReader
        plan = LoadResearchPlan(config_dir, strategy_config_path)
        return ExecuteSelectionResearch(SelectionEvidenceReader(command.evidence_dir), plan, evaluation_at=now())
    if isinstance(command, research_commands.IndustryAuditCommand):
        from trader.training.application.historical_industry_audit import AuditHistoricalIndustry
        return AuditHistoricalIndustry(command_evidence.HistoricalIndustryEvidenceReader(command.history_root, sqlite_policy=sqlite_policy)).execute(
            required_sample_codes=command.required_sample_codes, tushare_access_points=command.tushare_access_points
        )
    if isinstance(command, research_commands.HoldoutCommand):
        from trader.training.application.terminal_holdout_execution import (
            ExecuteTerminalHoldout,
            InspectTerminalHoldout,
        )
        from trader.training.infra.research.terminal_holdout_inputs import TerminalHoldoutInputFiles
        parents = command_evidence.TerminalHoldoutParentsReader(command.parent_dir, command.openings)
        source = TerminalHoldoutInputFiles(command.evidence_dir, command.openings, cancel_requested=cancel_requested)
        plan = LoadResearchPlan(config_dir, strategy_config_path)
        if command.output_dir is None:
            return InspectTerminalHoldout(parents, source, plan, now=now, cancel_requested=cancel_requested)
        return ExecuteTerminalHoldout(
            parents, source, command_evidence.TerminalConclusionPublisher(command.output_dir), plan,
            TrainingMemoryBudget(FittingMemoryCapacity(LoadTrainingResourceSettings(config_dir.parent, "unknown").memory)),
            now=now, monotonic=time.monotonic, cancel_requested=cancel_requested,
        ).execute()

    from trader.download.infra.history_source_capability import FreeHistorySourceCapability
    from trader.training.infra.research.capability_http import BoundedCapabilitySession
    from trader.training.infra.research.h1_point_in_time_capability import FreeSourceH1CapabilityProbe

    with OpenExternalHttp() as session:
        transport = BoundedCapabilitySession(session, timeout_seconds=command.timeout_seconds, monotonic=time.monotonic)
        probe = FreeSourceH1CapabilityProbe(FreeHistorySourceCapability(transport), timeout_seconds=command.timeout_seconds)
        if isinstance(command, research_commands.CapabilityCommand):
            from trader.training.application.capability_completion import CompleteCapabilityEvidence
            from trader.training.infra.research.h1_point_in_time_snapshot import SQLiteH1PointInTimeSnapshot

            return CompleteCapabilityEvidence(
                probe, SQLiteH1PointInTimeSnapshot(command.runtime_dir, sqlite_policy=sqlite_policy),
                command_evidence.CapabilityEvidencePublisher(command.output_dir),
            ).execute(code=command.code, historical_anchor_date=command.anchor_date)
        if isinstance(command, research_commands.QualificationCommand):
            from trader.download.infra.history_snapshot_inspection import InspectHistorySnapshot
            from trader.training.application.point_in_time_data_qualification import QualifyPointInTimeData

            return QualifyPointInTimeData(
                partial(InspectHistorySnapshot, command.history_root, verify_partitions=True, sqlite_policy=sqlite_policy),
                command_evidence.HistoricalIndustryEvidenceReader(command.history_root, sqlite_policy=sqlite_policy),
                probe,
            ).execute(code=command.code, historical_anchor_date=command.anchor_date)
    raise TypeError("unsupported research evidence command")


def BuildSystem(  # noqa: PLR0915 - the sole composition root explicitly wires runtime resource owners
    config_path: str | Path,
    *,
    scoring_profile: ScoringProfileId | None = None,
    runtime_scope: ScoringProfileId | None = None,
    owns_shared_runtime: bool = True,
    shared_inputs: composition_inputs.SharedRecommendationInputs | None = None,
    recommendation_rounds: RecommendationRounds | None = None,
    publication_lock: threading.RLock | None = None,
    freeze_events: UnifiedFreezeEventStream | None = None,
    configuration: composition_inputs.RecommendationConfiguration | None = None,
    gpt_market: market_selection.GptMarketCapture | None = None,
    rankings: ProfileRankings | None = None,
) -> ApplicationSystem[SQLiteFreezeTraceIndex, SQLiteOutcomeEvidenceIndex, UnifiedWebServices, Flask]:
    settings = configuration.runtime if configuration is not None else LoadRuntimeSettings(config_path)
    sqlite_policy = BuildSQLitePolicy(settings)
    file_verification = SQLiteVerificationCache(settings.runtime_dir / "sqlite-verification")
    budget_path = settings.runtime_dir / "deepseek/state.json"
    if runtime_scope is not None:
        settings = replace(settings, runtime_dir=settings.runtime_dir / "profiles" / runtime_scope)
    if owns_shared_runtime:
        PrepareRuntimeDisk(settings)
    strategy = (configuration.strategy if configuration is not None
                else LoadStrategySettings(settings.strategy_config_path, scoring_profile=scoring_profile))
    profile_id = strategy.scoring_profile
    targets = strategy.prediction_targets
    tomorrow_target = targets.for_profile(profile_id, Strategy.TOMORROW)
    d25_target = targets.for_profile(profile_id, Strategy.D25)
    paths = settings.data_paths
    from trader.training.infra.tomorrow.settings import LoadTomorrowFitSettings

    tomorrow_predictor = startup_readiness.LoadTomorrowForStartup(paths, profile_id, tomorrow_target, settings.project_root)
    watchlist = configuration.watchlist if configuration is not None else strategy_settings.LoadLongWatchlist(settings.long_watchlist_path)
    now = _utc_now
    latency = LatencyWaterfall()
    cadence_policy = policy_settings.BuildCadencePolicy(settings.pipeline)
    cadence_planner = CadencePlanner(cadence_policy, started_at=ShanghaiClock(now).now())
    workers = _build_worker_context(settings, latency, shared_inputs.workers if shared_inputs else None)
    context = composition_inputs.RuntimeBuildContext(
        settings, strategy, watchlist, f"{settings.config_version}+{strategy.strategy_version}",
        now, latency, cadence_policy, workers, owns_shared_runtime,
    )
    persistence = BuildPublicationPersistence(
        context, shared_inputs.budget if shared_inputs else None, budget_path=budget_path,
        sqlite_policy=sqlite_policy, tomorrow_target=tomorrow_target,
    )
    training_settings = training_config.LoadRuntimeTrainingSettings(settings.project_root, profile_id)
    model_failure = "production_model_missing"
    try:
        loaded_profile = LoadProductionD25Profile(
            paths.shared_models, profile_id, d25_target, history_sessions=training_settings.history_sessions,
        )
    except ScoringModelsUnavailableError as exc:
        loaded_profile = None
        model_failure = exc.code
    startup_readiness.WarnMissingLocalData(paths, profile_id, model_failure=model_failure if loaded_profile is None else None)
    market = _build_market_inputs(context, shared_inputs, training_settings, sqlite_policy, file_verification)
    calendar, run_scope, market_data = market.calendar, market.run_scope, market.market_data
    review_cache = shared_inputs.review_cache if shared_inputs else ReviewCache(
        shared_cache=workers.market_cache,
        config_version=BuildSharedReviewCacheIdentity(settings.deepseek),
    )
    reviewer = DeepSeekReviewer.from_context(context, persistence.budget, DisabledDeepSeekClient(), review_cache)
    loaded_publications, forecast_models = startup_readiness.ReportLoadedModels(loaded_profile, tomorrow_predictor)
    model_publications = PublishedTrainingState(
        paths.history, paths.shared_models, loaded_publications,
        maintenance_path=paths.training_maintenance, owned_profile=profile_id, wall_clock=ShanghaiClock(now).now,
        sqlite_policy=sqlite_policy, prediction_targets=targets,
        tomorrow_settings=LoadTomorrowFitSettings(settings.project_root, profile_id),
        startup_inspections=configuration.startup_profile_inspections if configuration is not None else None,
        load_expectation=HistoryTrainingExpectationReader(
            ShareIndustry(paths.share).read,
            partial(training_config.LoadD25TrainingSettings, settings.project_root),
            lambda: LoadTrainingResourceSettings(settings.project_root, settings.disk_medium or "unknown").cpu.profile_threads,
        ).read,
    )
    model_scoring = profile_factory.BuildProfileScoring(
        profile_id, loaded_profile,
        history_sessions=training_settings.history_sessions, model_failure=model_failure,
        maintenance=model_publications.status,
        tomorrow_predictor=tomorrow_predictor, tomorrow_target=tomorrow_target, d25_target=d25_target,
    )
    scoring = composition_inputs.RuntimeScoringContext(
        model_scoring, forecast_models, tomorrow_predictor is not None, loaded_profile is not None,
    )
    publication_io = PublicationIoTracker(now=ShanghaiClock(now).now, monotonic=time.monotonic)
    authorized_strategies = scoring.authorized_strategies()
    publication = _build_publication(
        context,
        composition_inputs.RuntimePublicationDependencies(
            partial(run_scope.next_sequence, persistence.sequence.allocate), persistence.records, market_data, persistence.outcomes,
        ),
        publication_io=publication_io,
        authorized_strategies=authorized_strategies,
        publication_lock=publication_lock,
        freeze_events=freeze_events, sqlite_policy=sqlite_policy,
    )
    scheduler = _build_scheduler(
        context, market, scoring, persistence, publication, reviewer, publication_io=publication_io,
        authorized_strategies=authorized_strategies, recommendation_rounds=recommendation_rounds, cadence_planner=cadence_planner,
        gpt_market=gpt_market, rankings=rankings,
    )
    input_preloader = RegisterProfileInputs(
        context, market, shared_inputs,
        initialize_models=model_publications.initialize, observe_models=model_publications.observe_publication,
        model_version=startup_readiness.ProfileModelIdentity(loaded_profile, tomorrow_predictor, model_failure),
    )
    supervisor = runtime_supervisor.RuntimeSupervisor(
        scheduler,
        runtime_supervisor.RuntimeSupervisorConfig(
            now=now,
            initializers=StartupInitializers(
                context, run_scope, market_data, persistence, publication, initialize_budget=shared_inputs is None,
            ),
            interval_seconds=runtime_supervisor.SchedulerIntervalSeconds,
            shutdown_timeout_seconds=settings.pipeline.shutdown_timeout_seconds,
        ),
    )
    web_services = UnifiedWebServices(
        publication.freeze_queries,
        publication.freeze_events,
        lambda: _runtime_status(scheduler, reviewer, market_data.health, model_scoring.status()),
        WebApiConfig(settings.pipeline.publish_heartbeat_seconds, settings.api.web_snapshot_retention_seconds),
        profile_id,
        partial(ReadModelOverview, model_publications.status, market_data.history.confirmed_data_cutoff,
                calendar.open_dates, ShanghaiClock(now).now),
    )
    return composition_inputs.ProfileApplication(
        context, market, persistence, publication, create_app=partial(CreateApp, services=web_services),
        supervisor=supervisor, scheduler=scheduler, preloader=input_preloader, web_services=web_services,
        review_cache=review_cache, owns_shared_resources=shared_inputs is None,
    )


def BuildProfiledSystem(
    config_path: str | Path, *, profiles: tuple[ScoringProfileId, ...] | None = None,
    runtime: RuntimeSettings | None = None,
) -> ProfiledApplicationSystem[Flask]:
    """Build the selected profiles with one shared resource owner and read-only surface."""
    settings = runtime if runtime is not None else LoadRuntimeSettings(config_path)
    selected = settings.default_server_profiles if profiles is None else ",".join(profiles)
    profiles = profile_selection.ParseProfileSelection(selected)
    default_profile = "v2" if "v2" in profiles else profiles[0]
    strategies = strategy_settings.LoadProfileStrategySettings(settings.strategy_config_path, profiles)
    default_strategy = next(strategy for strategy in strategies if strategy.scoring_profile == default_profile)
    configuration = composition_inputs.RecommendationConfiguration(
        settings, default_strategy, strategy_settings.LoadLongWatchlist(settings.long_watchlist_path),
        StartupProfileInspections() if len(profiles) > 1 else None,
    )
    publication_lock = threading.RLock()
    freeze_events = UnifiedFreezeEventStream(
        history_size=settings.api.sse_history_size,
        client_queue_size=settings.api.sse_client_queue_size,
        subscriber_limit=settings.api.sse_max_clients,
    )
    rounds = RecommendationRounds(
        round_timeout_seconds=settings.pipeline.round_timeout_seconds,
        publish_batch_event=freeze_events.publish_batch,
    )
    cancelled = threading.Event()
    client = BuildOpenAIClient(settings, cancelled.is_set)
    rankings = ProfileRankings(AstraRanking(client), SQLiteProfileRankings(settings.data_paths.root / "profile_orders.sqlite3"))
    build_profile = partial(
        BuildSystem,
        config_path, rankings=rankings if settings.gpt.enabled else None,
        recommendation_rounds=rounds,
        publication_lock=publication_lock,
        freeze_events=freeze_events,
    )
    capture = market_selection.GptMarketCapture()
    primary = build_profile(runtime_scope=default_profile, configuration=configuration,
                            gpt_market=capture if settings.gpt.enabled else None)
    shared = composition_inputs.SharedRecommendationInputs.from_primary(primary)
    systems = [primary]
    for strategy in strategies:
        if strategy.scoring_profile != default_profile:
            systems.append(build_profile(
                runtime_scope=strategy.scoring_profile,
                configuration=replace(configuration, strategy=strategy),
                owns_shared_runtime=False,
                shared_inputs=shared,
            ))
    history_settings = LoadHistoryQuoteSettings(settings.project_root / "config/history_quotes.json")
    history_client = TencentClient(session_factory=_QUOTE_HTTP_FACTORY, timeout_seconds=history_settings.timeout_seconds,
                                   worker_pool=None)
    readers = tuple(system.records for system in systems)
    primary.input_preloader.register_startup_observer(partial(ReportSettlementHistory, readers))
    calendar = ChinaTradingCalendar(primary.market_data.references.reference, now=_utc_now)
    history_quotes = HistoryQuotes(readers,
        lambda codes, now, deadline, stop: history_client.fetch_quotes(codes, now, deadline=deadline, cancel_event=stop),
        ShanghaiClock(_utc_now).now, calendar.open_dates,
        policy_settings.BuildCadencePolicy(settings.pipeline).sessions,
        history_settings, price_source=primary.market_data.history.frozen_price_source,
    )
    for system in systems:
        system.freeze_queries.bind_history_quotes(history_quotes, history_quotes.price_path)
        for runtime_resource in system.history_runtimes:
            if isinstance(runtime_resource, history_views.HistoryReadViews):
                runtime_resource.bind_board_observer(history_quotes.prioritize)
    context = LiveNewsContext(capture, client) if client.active() else None
    news = BuildNewsRunner(settings, context, calendar.is_trading_day, cancelled.is_set, now=_utc_now, client=client)
    indexes = tuple((system.profile_id, system.freeze_index) for system in systems)
    boards = partial(market_research.CurrentReviewBoards, indexes, news.now)
    review = seat_review.BuildSeatReviewRunner(client, boards, settings.gpt_schedule, news.now, time.monotonic,
                                              risk=primary.selection_risk, financials=primary.selection_financials)
    originals = selection_originals.SelectionOriginals(
        news.schedule, SQLiteSelectionJournal(settings.data_paths.root / "selection.sqlite3"),
        market_selection.GptMarketSelection(
            capture, gpt_selection.OpenAISelectionSource(client), news.now, time.monotonic,
            financials=primary.selection_financials, market_batch_size=settings.gpt_schedule.market_batch_size,
            risk=primary.selection_risk, top_k=settings.gpt_schedule.top_k),
        news.now, news.is_trading_day, news.is_primary, news.enabled,
    )
    access = client.local_access
    timing = market_research.SelectionTiming(
        access.scan_seconds, access.tomorrow_seconds, access.d25_seconds, access.timeout_seconds,
    ) if access else None
    policy = default_strategy.company_scoring
    recheck = CompanyRecheck(SyncProjectionExport(
        settings.data_paths, BuildSQLitePolicy(settings), policy.events, policy.enabled,
        news.now, time.monotonic, cancelled.is_set,
    ), client.open_http, time.sleep) if access else None
    jobs = market_research.ResearchJobs(
        news, originals, review, boards, freeze_events, cancelled, timing, rankings, indexes,
        company_notice=recheck.notice if recheck else None, company_refresh=recheck.refresh if recheck else None,
    )
    primary_web = replace(primary.web_services, read_hotspots=news.read, read_research=jobs.read_current, research_status=jobs.read_status)
    systems[0] = replace(
        primary, history_runtimes=(*primary.history_runtimes, history_quotes),
        market_research=market_research.MarketResearch(jobs), web_services=primary_web,
        create_app=partial(CreateApp, services=primary_web),
    )
    web_profiles = {system.profile_id: system.web_services for system in systems}
    web = ProfiledWebServices(
        profiles={profile: web_profiles[profile] for profile in profiles},
        default_profile=default_profile,
        long_profile=default_profile,
        prediction_targets=default_strategy.prediction_targets,
        config=primary.web_services.config,
        history_quotes=history_quotes,
    )
    return ProfiledApplicationSystem(settings, CreateApp(services=web), tuple(systems))


def _build_market_inputs(
    context: composition_inputs.RuntimeBuildContext, shared_inputs: composition_inputs.SharedRecommendationInputs | None,
    training_settings: training_config.ProfileTrainingSettings | V1TrainingSettings, sqlite_policy: SQLiteIoPolicy,
    file_verification: SQLiteVerificationCache,
) -> composition_inputs.RuntimeMarketInputs:
    settings, strategy, workers, now = context.settings, context.strategy, context.workers, context.now
    paths = settings.data_paths
    policy = strategy.company_scoring
    source = PublishedShareInputs(paths.share, policy.events, policy.enabled, ShanghaiClock(now).now)
    if shared_inputs:
        references = shared_inputs.market.references
        run_scope = shared_inputs.run_scope
        eligibility = shared_inputs.eligibility
    else:
        references = PublishedReferences(
            source.read, source.identity, source.read_industries,
            max_age_seconds=_fixed_cache_ttl(settings, "security_master_calendar"),
            reserve_bytes=partial(workers.market_cache.reserve_resident, "security_master_calendar", "startup_reference"),
        )
    calendar = ChinaTradingCalendar(references.reference, now=now)
    if not shared_inputs:
        run_scope = RecommendationRunScope(
            True, references.initialize, calendar.open_dates, ShanghaiClock(now).now, lambda: uuid4().hex
        )
        eligibility = CompanyEligibility(
            PublishCompanyExclusions(ShareExclusions(
                source,
                SQLiteCompanyFactsIndex(
                    paths.recommendation_exclusions, event_policy=policy.events,
                    cancel_requested=lambda: eligibility.write_cancelled, sqlite_policy=sqlite_policy,
                ),
            )),
            workers=workers.company_pool,
        )
    market_data = _build_market_data(
        context,
        calendar,
        references,
        company_reader=source,
        eligibility=eligibility,
        training_settings=training_settings,
        shared_market=shared_inputs.market if shared_inputs else None, sqlite_policy=sqlite_policy, verification_cache=file_verification,
    )
    financials = PublishedSelectionFinancials(source, strategy.long_research.financial_max_age_days)
    risk = PublishedSelectionRisk(source, policy.events.unlock_days, strategy.long_research.pledge_thresholds[0],
                                  strategy.long_research.unlock_thresholds[0], open_dates=calendar.open_dates)
    return composition_inputs.RuntimeMarketInputs(calendar, run_scope, eligibility, market_data, financials, risk)


def _build_scheduler(
    context: composition_inputs.RuntimeBuildContext, market: composition_inputs.RuntimeMarketInputs,
    scoring: composition_inputs.RuntimeScoringContext, persistence: composition_inputs.RuntimePersistenceContext,
    publication: composition_inputs.RuntimePublicationContext, reviewer: DeepSeekReviewer, *,
    publication_io: PublicationIoTracker, authorized_strategies: frozenset[Strategy],
    recommendation_rounds: RecommendationRounds | None, cadence_planner: CadencePlanner,
    gpt_market: market_selection.GptMarketCapture | None, rankings: ProfileRankings | None,
) -> SchedulerRuntime:
    settings, profile_id = context.settings, context.strategy.scoring_profile
    market_data, calendar, run_scope = market.market_data, market.calendar, market.run_scope
    outcomes = persistence.outcomes
    settlement = OutcomeSettlementService(market_data, outcomes, outcomes, session_distance=calendar.session_distance)
    clock = ShanghaiClock(context.now)
    model_scoring = scoring.service
    policy = policy_settings.BuildRecommendationPolicy(context.strategy, quote_sessions=context.cadence_policy.sessions)
    candidate_filtering = CandidateFilteringService(policy, model_scoring)
    local_scoring = LocalScoringService(model_scoring, RankingSelectionService(), RiskControlService())
    market_inputs = source_router.MarketInputCoordinator(
        market_data,
        dependencies=source_router.InputRefreshDependencies(
            publication.long_runtime,
            policy,
            clock.now,
            model_scoring,
            candidate_filtering,
            monotonic=time.monotonic,
            gpt_market=gpt_market,
        ),
    )
    freeze_builder = local_freeze_builder.LocalFreezeBuilder(
        market_inputs,
        config_version=context.effective_config_version,
        dependencies=local_freeze_builder.FreezeBuildDependencies(
            policy,
            publication.freeze_drafts,
            clock.now,
            model_scoring,
            local_scoring,
            partial(PrepareResearchAuditFactory, adoption=market_data.research.replay_adoption,
                    reference=lambda: market_data.references.versions().get("security_master")),
            monotonic=time.monotonic,
            loaded_models=scoring.forecasts,
            model_adopted_at=publication.freeze_index.model_adopted_at,
            open_dates=calendar.open_dates,
            project_order=partial(rankings.project, profile_id) if rankings else None,
            next_sequence=lambda: run_scope.next_sequence(
                lambda: persistence.sequence.allocate(width=2, minimum=publication.freeze_index.next_scored_sequence)
            ),
        ),
    )
    deepseek = DeepSeekAdapter(reviewer, policy, freeze_builder, ScoreFusionService(), now=clock.now)

    return SchedulerRuntime(
        RuntimeDependencies(
            control_pool=context.workers.control_pool,
            clock=clock,
            calendar=calendar,
            cadence=cadence_planner,
            market_refresh=market_inputs,
            freezes=freeze_builder,
            reviews=deepseek,
            index=publication.freeze_index,
            observer=publication.observer,
            sealing=FreezeAdapter(publication.tomorrow_freezer, publication.d25_freezer),
            settlement=OutcomeSettlementAdapter(market_data, settlement),
            tomorrow_model_ready=scoring.tomorrow_ready,
            d25_model_ready=scoring.d25_ready,
            formal_freeze_strategies=authorized_strategies,
            tomorrow_settlement=TomorrowOutcomeSettlementService(market_data, outcomes).settle,
            d25_settlement=D25OutcomeSettlementService(market_data, outcomes).settle,
            settlement_publication=market_data.history.settlement_publication,
            settlement_scan_at_start=outcomes.settlement_scan_at_start,
            research_factory=ResearchRuntime,
            publish_freeze=partial(publication.freeze_events.publish_committed, profile=profile_id),
            latency=context.latency,
            record_round_latency=market_data.quotes.gateway.record_local_latency,
            publication_io=publication_io,
            run_scope=run_scope,
            long_quotes=publication.long_runtime,
            rounds=(
                recommendation_rounds
                if recommendation_rounds is not None
                else RecommendationRounds(
                    round_timeout_seconds=settings.pipeline.round_timeout_seconds,
                    publish_batch_event=publication.freeze_events.publish_batch,
                )
            ),
            round_profile=profile_id,
            prepare_publication=lambda: run_scope.run_live(lambda: persistence.sequence.prepare(
                width=8, minimum=publication.freeze_index.next_scored_sequence,
            )),
        ),
        config_version=context.effective_config_version,
        shutdown_timeout_seconds=settings.pipeline.shutdown_timeout_seconds,
    )


def _runtime_executor(settings: ExecutorSettings | PriorityExecutorSettings, name: str) -> BoundedExecutor:
    """Translate the scheduler limits once, including reserved urgent workers."""
    return BoundedExecutor(
        worker_count=settings.workers,
        urgent_worker_count=settings.urgent_workers,
        queue_capacity=settings.queue_capacity,
        thread_name_prefix=name,
    )


def _build_worker_context(
    settings: RuntimeSettings, latency: LatencyWaterfall, shared: RuntimeWorkerResources | None = None
) -> RuntimeWorkerResources:
    executors = settings.pipeline.executors
    control_pool = _runtime_executor(executors.control, "trader-control")
    if shared is not None:
        return replace(shared, control_pool=control_pool)
    company_pool = BoundedExecutor(
        worker_count=1,
        queue_capacity=1,
        thread_name_prefix="company-exclusions",
    )
    data_pool = _runtime_executor(executors.source_data, "source-data")
    source_lanes = SourceLaneScheduler(data_pool, latency=latency)
    quote_pool = _runtime_executor(executors.candidate_quotes, "candidate-quotes")
    market_quote_pool = _runtime_executor(executors.market_quotes, "market-quotes")
    minute_pool = _runtime_executor(executors.intraday_minutes, "intraday-minutes")
    market_cache: BoundedLruCache[object] = BoundedLruCache(
        settings.market_data.cache_policy, cadence_seconds=settings.pipeline.cadence_seconds, wall_clock=_utc_now
    )
    return RuntimeWorkerResources(
        control_pool=control_pool,
        data_pool=data_pool,
        quote_pool=quote_pool,
        market_quote_pool=market_quote_pool,
        minute_pool=minute_pool,
        company_pool=company_pool,
        source_lanes=source_lanes,
        market_cache=market_cache,
        http_executor=BuildHttpExecutor(executors.http_workers),
    )


def _build_market_data(
    context: composition_inputs.RuntimeBuildContext,
    calendar: ChinaTradingCalendar,
    references: PublishedReferences,
    *,
    company_reader: PublishedShareInputs,
    training_settings: training_config.ProfileTrainingSettings | V1TrainingSettings,
    eligibility: CompanyEligibility,
    shared_market: market_feature_service.MarketFeatureService | None = None, sqlite_policy: SQLiteIoPolicy,
    verification_cache: SQLiteVerificationCache | None = None,
) -> market_feature_service.MarketFeatureService:
    settings, strategy = context.settings, context.strategy
    paths = settings.data_paths
    workers = context.workers
    now = context.now
    data_pool = workers.data_pool
    source_lanes = workers.source_lanes
    market_cache = workers.market_cache
    feature_builder = FeatureBuilder.from_settings(strategy, training_settings.momentum_horizons, market_cache)
    preload_hdd = shared_market is None and DiskProbe(settings.disk_medium).inspect(paths.history).kind == "hdd"
    published_history = ReadPublishedHistoryUseCase(SQLitePublishedHistorySnapshot(
        paths.history, sqlite_policy=sqlite_policy, verification_cache=verification_cache,
        read_ahead=HddHistoryReadAhead(time.monotonic) if preload_hdd else None,
    ))
    projection_owner = (
        shared_market.history.projection_owner
        if shared_market
        else SharedHistoryProjection(
            published_history,
            monotonic=time.monotonic,
            settings=settings.pipeline.history_preload,
            reserve_bytes=partial(market_cache.reserve_resident, "security_master_calendar", "qfq_shared_bars"),
        )
    )
    history_cache = PublishedHistoryCache(
        published_history,
        lookback_sessions=training_settings.history_sessions,
        monotonic=time.monotonic,
        outcome_history=published_history,
        open_dates=calendar.open_dates,
        reserve_bytes=partial(
            market_cache.reserve_resident, "security_master_calendar", f"qfq_{strategy.scoring_profile}"
        ),
        require_input_binding=True,
        learned_rank_inputs=strategy.scoring_profile == "v1",
        sequence_inputs=strategy.scoring_profile == "v5",
        projection_owner=projection_owner,
    )
    if shared_market is None:
        open_recommendation_http = partial(RequestsHttpTransport, execute_request=workers.http_executor.execute)
        intraday_client = EastmoneyClient(
            session_factory=open_recommendation_http,
            timeout_seconds=settings.market_data.candidate_timeout_seconds,
            worker_pool=workers.minute_pool,
            cancel_requested=lambda: source_lanes.is_stopped("eastmoney_intraday"),
            wall_clock=now,
            monotonic=time.monotonic,
        )
        sina = SinaClient(
            worker_pool=workers.quote_pool,
            session_factory=open_recommendation_http,
            timeout_seconds=settings.market_data.sina_timeout_seconds,
            cancel_requested=lambda: source_lanes.is_stopped("sina"),
            wall_clock=now,
        )
        tencent = TencentClient(
            session_factory=open_recommendation_http,
            timeout_seconds=settings.market_data.candidate_timeout_seconds,
            cancel_requested=lambda: source_lanes.is_stopped("tencent"),
            wall_clock=now,
            worker_pool=workers.quote_pool,
        )

        quote_population = ReadQuotePopulation(
            references.static_reference, eligibility.exclusions, references.historical_st_eligibility, now,
        )
        tencent_market_client = TencentClient(
            session_factory=open_recommendation_http,
            timeout_seconds=settings.market_data.candidate_timeout_seconds,
            cancel_requested=lambda: source_lanes.is_stopped("tencent_market"),
            wall_clock=now,
            worker_pool=workers.market_quote_pool,
        )
        tencent_market = TencentFullMarketSource(
            tencent_market_client, quote_population.execute, request_attempts=settings.market_data.full_market_quote_attempts
        )
        gateway = MarketDataGateway(
            tencent_market,
            sina,
            tencent,
            minimum_market_rows=settings.market_data.minimum_market_rows,
            circuit_breaker_failures=settings.market_data.circuit_breaker_failures,
            circuit_breaker_seconds=settings.market_data.circuit_breaker_seconds,
            full_market_primary_timeout_seconds=settings.market_data.full_market_primary_timeout_seconds,
            full_market_fetchers={
                "tencent_market": lambda deadline, cancel_event: tencent_market.fetch_market(
                    deadline=deadline, cancel_event=cancel_event
                ),
                "sina": lambda deadline, cancel_event: sina.fetch_market(deadline=deadline, cancel_event=cancel_event),
            },
            recovery_probes={"tencent_market": tencent_market.probe_market, "sina": sina.probe_market},
            worker_pool=data_pool,
            source_lanes=source_lanes,
            cache=market_cache,
            source_contracts=settings.market_data.source_contracts,
            config_version=settings.config_version,
            wall_clock=now, quote_sessions=context.cadence_policy.sessions,
            latency=context.latency,
            listing_open_dates=calendar.open_dates,
        )
        runner = MarketTaskRunner(
            worker_pool=data_pool,
            source_lanes=source_lanes,
            cache=market_cache,
            source_contracts=settings.market_data.source_contracts,
            config_version=settings.config_version,
            wall_clock=now,
        )
        research = PublishedCompanyResearch(
            company_reader,
            wall_clock=now, open_dates=calendar.open_dates, monotonic=time.monotonic,
            reserve_bytes=partial(market_cache.reserve_resident, "security_master_calendar", "company"),
            source_versions=references.versions,
            config_version=settings.config_version,
            company_policy=strategy.company_scoring,
            financial_max_age_days=strategy.long_research.financial_max_age_days,
            preload_settings=settings.pipeline.company_preload,
            financial_scoring_reader=company_reader,
        )
        intraday_loader = IntradayLoader(
            intraday_client, runner, tail_policy=strategy.tomorrow_tail_signal,
            workers=settings.pipeline.executors.intraday_minutes.workers,
            minute_pool=workers.minute_pool,
            ttl_seconds=_fixed_cache_ttl(settings, "intraday_minutes"),
            batch_timeout_seconds=settings.market_data.candidate_timeout_seconds,
            capacity=settings.market_data.cache_policy.datasets["intraday_minutes"].capacity,
            monotonic=time.monotonic,
        )
    else:
        gateway = shared_market.quotes.gateway
        runner = shared_market.runner
        research = shared_market.research
        intraday_loader = shared_market.intraday
    quote_cache = QuoteCache(
        QuoteCacheDependencies(gateway, feature_builder, history_cache, references),
        market_ttl_seconds=min(context.cadence_policy.intervals[PipelineTask.FULL_MARKET].values()),
        candidate_capacity=settings.market_data.cache_policy.datasets["candidate_quotes"].capacity,
        monotonic=time.monotonic,
    )
    market_health = MarketDataHealth(
        MarketDataHealthDependencies(quote_cache, history_cache, research, intraday_loader, references, eligibility),
        wall_clock=now,
    )
    return market_feature_service.MarketFeatureService(
        market_feature_service.MarketFeatureDependencies(
            quote_cache,
            history_cache,
            research,
            intraday_loader,
            references,
            runner,
            market_health,
            eligibility,
            time.monotonic,
            StaticMarketPipeline(
                eligibility,
                cache=StaticMarketCache(
                    reserve=lambda snapshots: market_cache.reserve_resident(
                        "security_master_calendar", "static_eligibility", len(CanonicalJsonBytes(snapshots))
                    )
                )
                if shared_market is None
                else shared_market.static_cache,
                monotonic=time.monotonic,
                historical_st_eligibility=references.historical_st_eligibility,
                blacklist_codes=frozenset(strategy.hard_filters.blacklist_codes),
                quote_sessions=context.cadence_policy.sessions,
            ),
        )
    )


def _build_publication(
    context: composition_inputs.RuntimeBuildContext,
    dependencies: composition_inputs.RuntimePublicationDependencies,
    *,
    publication_io: PublicationIoTracker,
    authorized_strategies: frozenset[Strategy],
    publication_lock: threading.RLock | None,
    freeze_events: UnifiedFreezeEventStream | None, sqlite_policy: SQLiteIoPolicy,
) -> composition_inputs.RuntimePublicationContext:
    settings, records, market_data = context.settings, dependencies.records, dependencies.market_data
    freeze_index = UnifiedFreezeIndex(transaction_lock=publication_lock)
    freeze_drafts = UnifiedFreezeDraftIndex()
    freeze_events = freeze_events or UnifiedFreezeEventStream(
        history_size=settings.api.sse_history_size,
        client_queue_size=settings.api.sse_client_queue_size,
        subscriber_limit=settings.api.sse_max_clients,
    )
    clock = ShanghaiClock(context.now)
    views = history_views.HistoryReadViews(records, dependencies.outcomes)
    query_sources = read_only_queries.FreezeQuerySources(None, views, market_data.references, market_data.research,
                                                        open_dates=market_data.history.projection_calendar)
    freeze_queries = read_only_queries.UnifiedFreezeQueries(freeze_index, freeze_drafts, views, clock, query_sources)
    research_trace = SQLiteFreezeTraceIndex(
        settings.data_paths.research(context.strategy.scoring_profile),
        limits=ResearchTraceLimits(events_per_trade_date=max(2048, settings.pipeline.event_queue_size * 4)), sqlite_policy=sqlite_policy,
    )
    observer = AsyncFreezeObserver[FreezeObservation](
        (research_trace.record,),
        capacity=max(1, min(16, settings.pipeline.event_queue_size)),
        thread_name="trader-freeze-observer",
        prepare=FreezeObservation.materialize,
    )
    freezer = partial(
        freeze_coordinator.ScoredFreezeCoordinator,
        freeze_index,
        records,
        clock,
        runtime_identity=freeze_coordinator.FreezeRuntimeIdentity(
            context.effective_config_version, context.strategy.strategy_version
        ),
        publication_io=publication_io,
    )
    return composition_inputs.RuntimePublicationContext(
        freeze_index,
        freeze_drafts,
        research_trace,
        LongRuntime(
            LongRuntimeDependencies(
                market_data,
                freeze_index,
                context.now,
                freeze_events.publish_projection,
                context.owns_shared_runtime,
                next_sequence=dependencies.next_sequence,
                quote_max_age_seconds=settings.pipeline.long_quote_max_age_seconds,
                reviews=LongReviewSource(market_data, context.strategy.long_research),
                quote_sessions=context.cadence_policy.sessions,
            ),
            config_version=context.effective_config_version,
            watchlist_version=context.watchlist.watchlist_version,
            items=policy_settings.BuildLongItemDefinitions(context.watchlist),
            groups=policy_settings.BuildLongGroupDefinitions(context.watchlist),
        ),
        freeze_queries,
        views,
        freeze_events,
        freezer(strategy=Strategy.TOMORROW, production_authority=Strategy.TOMORROW in authorized_strategies),
        freezer(strategy=Strategy.D25, production_authority=Strategy.D25 in authorized_strategies),
        observer,
    )


def ExecuteCompanySupplement(settings: RuntimeSettings, *, cancel_requested: Callable[[], bool]) -> CompanySupplementResult:
    from trader.download.infra.company_supplement import RunCompanySupplement
    from trader.download.infra.company_sync_io import CompanySyncIoBudget
    from trader.infra.openai.candidates import ManualCandidateExtractor

    config = download_settings.LoadCompanySyncConfiguration(settings.project_root)
    duration = min(config.round_timeout_seconds or float("inf"), settings.pipeline.round_timeout_seconds)
    deadline = time.monotonic() + duration
    budget = CompanySyncIoBudget(deadline=deadline, monotonic=time.monotonic, cancel_requested=cancel_requested)
    paths, sql = settings.data_paths, BuildSQLitePolicy(settings)
    policy = LoadCompanyScoringPolicy(settings.strategy_config_path)
    now = ShanghaiClock(_utc_now).now
    documents = CompanyDocumentFiles.from_configuration(paths.company_documents, config)
    manual_run = uuid4().hex
    client = BuildOpenAIClient(settings, budget.stopped)
    export = SyncProjectionExport(paths, sql, policy.events, policy.enabled, now, time.monotonic, budget.stopped)
    publisher = export.supplement_writer(budget)
    return RunCompanySupplement(
        paths=paths, event_policy=policy.events, sqlite_policy=sql, read_document=documents.read,
        now=now, monotonic=time.monotonic, deadline=deadline, cancel_requested=cancel_requested,
        manual_run=manual_run, extractor=ManualCandidateExtractor(client, manual_run),
        checkpoint=paths.company_raw / "financial_locations.json", publisher=publisher,
        export=partial(export.export_company, has_pending_publication=publisher.has_pending_publication),
    )


def ExecuteCompanySync(
    settings: RuntimeSettings, scope: CompanySyncRoundScope, *,
    cancel_requested: Callable[[], bool], report: SyncProgress, latest_only: bool = True,
) -> CompanySyncRoundResult:
    from trader.download.application.company_sync import InterruptedCompanySyncRound
    from trader.download.domain.company_sync import COMPANY_SYNC_FAMILIES, CompanySyncInterrupted
    from trader.download.infra import company_sync_runtime
    from trader.download.infra.company_disclosure_source import CninfoMarketDisclosureSource
    from trader.download.infra.company_document_ocr import CompanyOcrEngine, DetectCompanyOcr
    from trader.download.infra.company_document_parser import DetectCompanyText
    from trader.download.infra.company_http import CompanyRequestPacer
    from trader.download.infra.company_material_index import SQLiteCompanyMaterialIndex
    from trader.download.infra.company_normalized_index import SQLiteCompanyNormalizedIndex
    from trader.download.infra.company_raw_files import CompanyRawFiles
    from trader.download.infra.company_structured_source import EastmoneyCompanySource
    from trader.download.infra.company_sync_inputs import SQLiteCompanySyncInputs
    from trader.download.infra.company_sync_io import BuildCompanyRoundBudget, CompanySyncIoBudget
    from trader.download.infra.company_sync_journal import SQLiteCompanySyncRoundJournal

    if scope.families != COMPANY_SYNC_FAMILIES:
        raise ValueError("company_sync_full_scope_required")
    configuration = download_settings.LoadCompanySyncConfiguration(settings.project_root)
    company_policy = LoadCompanyScoringPolicy(settings.strategy_config_path)
    event_policy = company_policy.events
    sqlite_policy, paths = BuildSQLitePolicy(settings), settings.data_paths
    codes, cutoff = scope.codes, scope.cutoff
    duration = configuration.round_timeout_seconds
    deadline = None if duration is None else time.monotonic() + duration
    # Leave bounded time for the already authorized response and journal confirmation.
    source_deadline = None if deadline is None else deadline - 2.0
    io_budget = CompanySyncIoBudget(deadline=deadline, monotonic=time.monotonic, cancel_requested=cancel_requested)
    budget = BuildCompanyRoundBudget(configuration, deadline)
    progress = company_evidence_progress.CompanyRoundProgress(report, time.monotonic)
    progress.start(len(codes))

    def paused() -> CompanySyncRoundResult:
        result = InterruptedCompanySyncRound("", scope, budget, cancel_requested=cancel_requested, monotonic=time.monotonic)
        progress.finish(result, time_limit_seconds=duration, step_limit=budget.max_steps)
        return result

    stopped = io_budget.stopped

    with ExitStack() as resources:
        resources.enter_context(ProcessLock(paths.company_raw / "evidence.lock", label="sync company"))
        formal_path = paths.company
        facts = SQLiteCompanyFactsIndex(formal_path, event_policy=event_policy, sqlite_policy=sqlite_policy,
                                       cancel_requested=stopped, io_budget=io_budget, adoption_clock=ShanghaiClock(_utc_now).now)
        reader = company_facts_reader.SQLiteCompanyEvidenceReader(formal_path, event_policy=event_policy,
            sqlite_policy=sqlite_policy, io_budget=io_budget)
        journal = SQLiteCompanySyncRoundJournal(paths.company_sync, sqlite_policy=sqlite_policy, io_budget=io_budget,
            publication_identity=reader.publication_identity, observe_requests=progress.observe_requests,
            observe_request_failure=progress.observe_request_failure)
        documents = CompanyDocumentFiles.from_configuration(paths.company_documents, configuration)
        raw_files = CompanyRawFiles(paths.company_raw, capacity=configuration.raw_capacity_bytes,
            analysis_reserve=configuration.raw_analysis_reserve_bytes, free_reserve=configuration.temporary_disk_reserve_bytes,
            maximum_document_bytes=configuration.extended_document_limits.max_bytes)
        material = SQLiteCompanyMaterialIndex(paths.company_sources, facts=facts, documents=documents,
            event_policy=event_policy, sqlite_policy=sqlite_policy, raw_files=raw_files,
            cancel_requested=stopped, io_budget=io_budget)

        def clean_material() -> None:
            unfinished_round = journal.unfinished_round()
            if unfinished_round is None:
                raise ValueError("company_sync_cleanup_scope_missing")
            material.clean_material(unfinished_round.scope.cutoff)

        normalized = SQLiteCompanyNormalizedIndex(paths.company_sources, facts, event_policy=event_policy,
            sqlite_policy=sqlite_policy, clean_material=clean_material, cancel_requested=stopped, io_budget=io_budget)
        inputs = SQLiteCompanySyncInputs(paths.company_sources, sqlite_policy=sqlite_policy, io_budget=io_budget)
        transport = resources.enter_context(OpenExternalHttp(authorize=journal.authorize_request,
            observe=journal.observe_attempt, inspect_response=journal.retain_directory_response, deadline_limit=source_deadline))
        structured = EastmoneyCompanySource(transport, monotonic=time.monotonic,
            timeout_seconds=configuration.source_timeout_seconds, cancel_requested=stopped)
        try:
            io_budget.check()
            ocr = DetectCompanyOcr(configuration.document_ocr_languages,
                deadline=deadline, monotonic=time.monotonic, check=io_budget.check)
            text = DetectCompanyText(deadline=deadline, monotonic=time.monotonic, check=io_budget.check)
            io_budget.check()
        except CompanySyncInterrupted:
            return paused()
        policies = company_evidence.BuildCompanyDocumentPolicies(configuration, ocr.identity, text_identity=text.identity)
        official = CninfoMarketDisclosureSource(transport, monotonic=time.monotonic, sleeper=time.sleep,
            timeout_seconds=configuration.source_timeout_seconds,
            document_download_timeout_seconds=configuration.document_download_timeout_seconds,
            document_parse_timeout_seconds=configuration.document_parse_timeout_seconds,
            request_interval_seconds=configuration.request_interval_seconds,
            document_limits=configuration.document_limits, extended_document_limits=configuration.extended_document_limits,
            document_policies=policies, text_capability=text,
            retain_document_response=journal.retain_document_response,
            ocr_engine=CompanyOcrEngine(ocr, timeout_seconds=configuration.document_ocr_timeout_seconds,
                page_timeout_seconds=configuration.document_ocr_page_timeout_seconds,
                max_pages=configuration.document_ocr_max_pages, dpi=configuration.document_ocr_dpi,
                cancel_requested=stopped, retry_each_page=True),
            cancel_requested=stopped, raw_files=raw_files,
            pacer=CompanyRequestPacer(configuration.request_interval_seconds, time.monotonic, time.sleep, stopped),
            text_reserve_bytes=configuration.text_task_reserve_bytes, ocr_reserve_bytes=configuration.ocr_task_reserve_bytes)

        def begin_scope(selected: CompanySyncRoundScope, financial: company_evidence.StructuredCompanyQuery) -> None:
            progress.configure_snapshots(
                stopped=stopped,
                read_fields=lambda frozen: reader.read_field_counts(
                    codes=frozen.codes, as_of=frozen.cutoff, scoring_as_of=ShanghaiClock(_utc_now).now(),
                    cancel_requested=stopped),
                read_financial=lambda frozen: normalized.financial_batch(financial, frozen.codes, frozen.cutoff),
                read_ratio=inputs.ratio_download_progress,
                read_capacity=raw_files.read_capacity,
                read_pending=lambda frozen: material.pending_registered_documents(frozen.codes, frozen.cutoff),
            )
            progress.begin_scope(selected)

        runtime = company_sync_runtime.CompanySyncRuntime(
            company_sync_runtime.CompanySyncDatabases(normalized, facts, material, journal, inputs),
            sources=company_sync_runtime.CompanySyncSources(
                financial=structured, ratio=structured, annual=structured, official=official,
                read_document=partial(documents.read, check=io_budget.check),
            ),
            policies=company_sync_runtime.CompanySyncPolicies(
                event_policy=event_policy, sqlite_policy=sqlite_policy, document_configuration=configuration,
                document_policies=policies, defer_research=not company_policy.enabled,
            ),
            observers=company_sync_runtime.CompanySyncObservers(
                scope=begin_scope, family=progress.observe_family, activity=progress.activity,
                financial_scoring=progress.observe_financial_scoring,
                download=lambda event: progress.download(event, journal.executing_step),
            ),
            io_budget=io_budget, sleeper=time.sleep, wall_clock=ShanghaiClock(_utc_now).now,
            source_ready=lambda: source_deadline is None or time.monotonic() < source_deadline,
        )
        try:
            runtime.initialize(codes, cutoff)
            with journal.writer_session():
                result = runtime.run(codes, cutoff, budget, cancel_requested=cancel_requested, monotonic=time.monotonic,
                                     latest_only=latest_only)
        except CompanySyncInterrupted:
            return paused()
        progress.finish(result, time_limit_seconds=duration, step_limit=budget.max_steps)
        return result
