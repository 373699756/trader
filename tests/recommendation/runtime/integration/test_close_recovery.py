from __future__ import annotations

import json
import threading
from dataclasses import replace
from datetime import date, datetime, timedelta
from functools import partial
from pathlib import Path
from unittest.mock import Mock

import pytest

from tests.helpers.download.company.company_score_ledger import BuildCompanyDocument, BuildCompanyFacts
from tests.helpers.recommendation import market_data
from tests.helpers.recommendation.company_replay_fixture import _D25Predictor
from tests.helpers.recommendation.cycle_fixture import BuildCycleFixture
from tests.helpers.recommendation.publication.freeze_identity import BuildScoredFreeze
from tests.helpers.recommendation.publication.tomorrow_projection import _verified_feature, _with_model_features
from tests.helpers.recommendation.runtime.input_runtime import (
    CycleRequestFixture,
    FreezeDependencies,
    MarketFixture,
    PolicyFixture,
    PrimeScoringCache,
)
from tests.helpers.recommendation.runtime.official_static_population import BuildStaticPopulationFixture
from tests.helpers.recommendation.runtime.scheduler import (
    CadenceFixture,
    DataRefresh,
    FixedClock,
    Freezes,
    NoopResearchRuntime,
    Sealing,
    Settlement,
    SharedReviews,
    TradingCalendar,
)
from tests.helpers.recommendation.scoring_helpers import BuildTestProfile
from tests.helpers.shared.configuration import RuntimeSettingsFixture, SQLitePolicyFixture
from tests.helpers.shared.reference_fixtures import PreparedFixture
from trader.download.domain.company_document_links import CompanyDocumentLinkSnapshot
from trader.download.domain.security_master import ListedSecurity
from trader.entrypoints.cli import Main
from trader.infra.settings.data_paths import DataPaths
from trader.infra.shutdown import ShutdownDeadline
from trader.infra.workers import BoundedExecutor
from trader.recommendation.application.outcome_settlement import OutcomeSettlementAdapter, OutcomeSettlementService
from trader.recommendation.application.pipeline.final_selection.freeze_projection import (
    BuildScoredLocal,
    ScoredProjectionInputs,
)
from trader.recommendation.application.pipeline.freeze_publish.draft_index import UnifiedFreezeDraftIndex
from trader.recommendation.application.pipeline.freeze_publish.freeze_coordinator import (
    FreezeRuntimeIdentity,
    ScoredFreezeCoordinator,
)
from trader.recommendation.application.pipeline.freeze_publish.freeze_events import FreezeObservation
from trader.recommendation.application.pipeline.freeze_publish.freeze_observers import AsyncFreezeObserver
from trader.recommendation.application.pipeline.freeze_publish.read_only_queries import UnifiedFreezeQueries
from trader.recommendation.application.pipeline.freeze_publish.runtime_adapters import FreezeAdapter
from trader.recommendation.application.pipeline.freeze_publish.snapshot_publisher import UnifiedFreezeIndex
from trader.recommendation.application.pipeline.local_score.model_router import ModelScoringRouter
from trader.recommendation.application.pipeline.local_score.tomorrow_probability import TomorrowProbabilityCapability
from trader.recommendation.application.ports.runtime import (
    DataRefreshUnavailableError,
    FreezeUnavailableError,
    SettlementUnavailableError,
)
from trader.recommendation.application.ports.scoring import D25NativeInput, TomorrowNativeInput
from trader.recommendation.application.runtime.cadence import (
    PipelineTask,
    ScheduledPipelineTask,
    SchedulePointKey,
    SchedulePointStatus,
)
from trader.recommendation.application.runtime.runtime_dependencies import RuntimeDependencies
from trader.recommendation.application.runtime.schedule import SHANGHAI, MarketPhase, SchedulePoint
from trader.recommendation.application.runtime.scheduler_runtime import SchedulerRuntime
from trader.recommendation.application.tomorrow.v2.plan import V2_TOMORROW_PLAN
from trader.recommendation.domain.market.epochs import CompanyAdoption
from trader.recommendation.domain.market.history_alignment import ModelHistoryQuality
from trader.recommendation.domain.market.models import Board
from trader.recommendation.domain.market.return_probabilities import ReturnProbabilities
from trader.recommendation.domain.outcomes.models import BenchmarkReturn
from trader.recommendation.domain.outcomes.prediction_target import PredictionTarget
from trader.recommendation.domain.publication.freeze_identity import CommittedFreezeRecord, FormalScoredFreeze
from trader.recommendation.domain.publication.model_use import LoadedForecastModel, PredictionDates
from trader.recommendation.domain.publication.models import Strategy
from trader.recommendation.infra.market_data.gateway import MarketDataGateway
from trader.recommendation.infra.market_data.published_references import PublishedReferences
from trader.recommendation.infra.persistence.freeze_records import SQLiteFreezeRecords
from trader.recommendation.infra.persistence.freeze_trace_index import SQLiteFreezeTraceIndex
from trader.recommendation.infra.persistence.outcome_evidence_index import SQLiteOutcomeEvidenceIndex
from trader.recommendation.infra.persistence.replay_capture import ReadReplayCapture
from trader.recommendation.infra.scoring.profile_factory import BuildProfileScoring
from trader.training.application.research_audit import PrepareResearchAuditFactory
from trader.training.domain.model_quality import ModelQuality
from trader.training.domain.probability_calibration import ProbabilityCalibration

WAIT_IDLE_SECONDS = 10.0


@pytest.mark.parametrize("authorized, model_ready", ((True, True), (False, True), (True, False)))
def test_close_retries_only_failed_startup_reads_before_market_or_settlement(tmp_path, authorized, model_ready):
    at = datetime(2026, 8, 11, 15, 5, tzinfo=SHANGHAI)
    clock, index = FixedClock(at), UnifiedFreezeIndex()
    tomorrow, d25 = Strategy.TOMORROW, Strategy.D25
    reads, writes = [], []

    class Records(SQLiteFreezeRecords):
        def load(self, strategy, trade_date):
            reads.append((strategy, trade_date))
            if strategy is tomorrow and reads.count((strategy, trade_date)) <= 2:
                raise OSError("controlled_read_failure")
            return super().load(strategy, trade_date)

        def commit(self, record):
            writes.append(record)
            super().commit(record)

    class NoCloseQuotes(DataRefresh):
        def refresh_task(self, request):
            self.task_requests.append(request)
            raise DataRefreshUnavailableError("close_quotes_unavailable")

    records = Records(tmp_path / "freeze.sqlite3", sqlite_policy=SQLitePolicyFixture())
    records.initialize()
    originals = tuple(
        CommittedFreezeRecord(FormalScoredFreeze(BuildScoredFreeze(strategy)), at, "scheduled")
        for strategy in (tomorrow, d25)
    )
    for original in originals:
        records.commit(original)
    freezers = tuple(
        ScoredFreezeCoordinator(
            index, records, clock, runtime_identity=FreezeRuntimeIdentity("new-config", "new-strategy"),
            strategy=strategy, production_authority=authorized,
        )
        for strategy in (tomorrow, d25)
    )
    assert [freezer.restore(at.date()).status for freezer in freezers] == ["persistence_failed", "already_frozen"]
    queries = UnifiedFreezeQueries(index, UnifiedFreezeDraftIndex(), records, clock)
    market, settlement = NoCloseQuotes(), Settlement()
    runtime = _close_runtime(
        clock, CadenceFixture(at), index, FreezeAdapter(*freezers), settlement, market,
        formal_strategies=frozenset({tomorrow, d25}) if authorized else frozenset(),
        tomorrow_ready=model_ready,
    )
    runtime.start()
    try:
        runtime._record_failure("refresh", "market_feature_calculation_cancelled", task=PipelineTask.FULL_MARKET)
        for offset in (0, 0.999, 1, 31):
            clock.current = at + timedelta(seconds=offset)
            runtime.submit_due(clock.current)
            assert runtime.wait_idle(WAIT_IDLE_SECONDS)
            if offset < 1:
                assert queries.current(tomorrow).status == "not_ready"
                assert settlement.calls == []
                assert reads == [(tomorrow, at.date()), (d25, at.date()), (tomorrow, at.date())]
        for original in originals:
            assert index.snapshot(original.strategy).formal == original
            view = queries.current(original.strategy)
            assert view.status == "ready" and view.frozen and view.freeze_version == original.freeze.version
        assert reads == [(strategy, at.date()) for strategy in (tomorrow, d25, tomorrow, tomorrow)]
        assert tuple(writes) == originals
        assert not any(request.task is PipelineTask.CLOSE_QUOTES for request in market.task_requests)
        assert runtime.status().last_error_code == "refresh:market_feature_calculation_cancelled"
        assert not any(request.phase == "close_fallback" for request in market.requests)
        assert len(settlement.calls) == 1
    finally:
        assert runtime.stop(ShutdownDeadline.start(2)).completed


def test_persistent_startup_read_error_allows_peer_recovery_and_bounds_settlement_wait(tmp_path):
    at = datetime(2026, 8, 11, 15, 5, tzinfo=SHANGHAI)
    clock, index, settlement = FixedClock(at), UnifiedFreezeIndex(), Settlement()
    tomorrow, d25 = Strategy.TOMORROW, Strategy.D25
    attempts = []

    class Records(SQLiteFreezeRecords):
        def load(self, strategy, trade_date):
            if strategy is tomorrow:
                attempts.append(clock.current)
                raise OSError("persistent_read_failure")
            return super().load(strategy, trade_date)

    records = Records(tmp_path / "freeze.sqlite3", sqlite_policy=SQLitePolicyFixture())
    records.initialize()
    freezers = tuple(
        ScoredFreezeCoordinator(
            index, records, clock, runtime_identity=FreezeRuntimeIdentity("config-current", "strategy-current"),
            strategy=strategy, production_authority=strategy is d25,
        )
        for strategy in (tomorrow, d25)
    )
    assert [freezer.restore(at.date()).status for freezer in freezers] == ["persistence_failed", "formal_freeze_unavailable"]
    runtime = _close_runtime(
        clock, CadenceFixture(at), index, FreezeAdapter(*freezers), settlement, DataRefresh(),
        formal_strategies=frozenset({d25}),
    )
    runtime.start()
    try:
        for offset in (0, 1, 3, 8, 18, 48):
            clock.current = at + timedelta(seconds=offset)
            runtime.submit_due(clock.current)
            assert runtime.wait_idle(WAIT_IDLE_SECONDS)
            assert index.snapshot(d25).formal.commit_kind == "close_fallback"
            assert index.snapshot(tomorrow).formal is None
        assert attempts == [at + timedelta(seconds=offset) for offset in (0, 0, 1, 3, 8, 18)]
        assert settlement.calls == [at + timedelta(seconds=18)]
    finally:
        assert runtime.stop(ShutdownDeadline.start(2)).completed


@pytest.mark.parametrize("transition", ("already_restored", "next_day", "midnight_during_read"))
def test_startup_retry_preserves_formal_record_and_trade_date(transition):
    at = datetime(2026, 8, 11, 23, 59, tzinfo=SHANGHAI)
    clock, index = FixedClock(at), UnifiedFreezeIndex()
    record = CommittedFreezeRecord(FormalScoredFreeze(BuildScoredFreeze()), at, "scheduled")
    attempts = []

    class Records:
        def load(self, strategy, trade_date):
            attempts.append(trade_date)
            if len(attempts) == 1:
                raise OSError("controlled_read_failure")
            clock.current += timedelta(minutes=1)
            return record

    freezer = ScoredFreezeCoordinator(
        index, Records(), clock, runtime_identity=FreezeRuntimeIdentity("config-current", "strategy-current"),
    )
    assert freezer.restore(at.date()).status == "persistence_failed"
    if transition == "already_restored":
        assert index.restore_formal(record)
    elif transition == "next_day":
        clock.current += timedelta(minutes=1)
    assert not freezer.retry_pending_restore(clock.current.date())
    assert attempts == [at.date()] * (2 if transition == "midnight_during_read" else 1)
    assert index.snapshot(Strategy.TOMORROW).formal == (record if transition == "already_restored" else None)


@pytest.mark.parametrize("failure", ("prepare", "local", "commit", "commit_after", "settlement"))
def test_close_recovery_retries_downstream_without_recollecting(tmp_path: Path, failure: str) -> None:
    at = datetime(2026, 8, 11, 15, 5, tzinfo=SHANGHAI)
    clock = FixedClock(at)
    index = UnifiedFreezeIndex()
    attempts = []
    builds = []
    events = []
    observations = []

    class RetryMarketRefresh(DataRefresh):
        def refresh(self, request):
            super().refresh(request)
            if failure == "prepare" and self.calls.count(Strategy.TOMORROW) == 1:
                if request.strategy is Strategy.TOMORROW:
                    raise DataRefreshUnavailableError("controlled_prepare_failure")

    class Builder(Freezes):
        def build_local(self, request):
            builds.append(request.strategy)
            if failure == "local" and request.strategy is Strategy.TOMORROW:
                if builds.count(Strategy.TOMORROW) == 1:
                    raise FreezeUnavailableError("controlled_local_failure")
            return super().build_local(request)

    class RecoverableFreezeRecords(SQLiteFreezeRecords):
        def commit(self, record):
            if record.strategy is Strategy.TOMORROW:
                attempts.append(record)
                if failure == "commit" and len(attempts) == 1:
                    raise OSError("controlled_write_failure")
            super().commit(record)
            if failure == "commit_after" and record.strategy is Strategy.TOMORROW and len(attempts) == 1:
                raise OSError("controlled_failure_after_durable_write")

    class Outcomes(Settlement):
        def settle(self, observed_at):
            assert all(index.snapshot(strategy).formal is not None for strategy in (Strategy.TOMORROW, Strategy.D25))
            super().settle(observed_at)
            if failure == "settlement" and len(self.calls) == 1:
                raise SettlementUnavailableError("controlled_settlement_failure")

    records = RecoverableFreezeRecords(tmp_path / "freeze.sqlite3", sqlite_policy=SQLitePolicyFixture())
    records.initialize()
    freezers = tuple(
        ScoredFreezeCoordinator(
            index,
            records,
            clock,
            runtime_identity=FreezeRuntimeIdentity("config-current", "strategy-current"),
            strategy=strategy,
        )
        for strategy in (Strategy.TOMORROW, Strategy.D25)
    )
    market_refresh, reviews, settlement = RetryMarketRefresh(), SharedReviews(), Outcomes()
    runtime = SchedulerRuntime(
        RuntimeDependencies(
            control_pool=BoundedExecutor(
                worker_count=2,
                urgent_worker_count=1,
                queue_capacity=4,
                thread_name_prefix="test-control",
            ),
            clock=clock,
            calendar=TradingCalendar(),
            cadence=CadenceFixture(at),
            market_refresh=market_refresh,
            freezes=Builder(),
            reviews=reviews,
            index=index,
            observer=AsyncFreezeObserver((observations.append,), capacity=4, thread_name="test-close-recovery"),
            sealing=FreezeAdapter(*freezers),
            settlement=settlement,
            research_factory=NoopResearchRuntime,
            publish_freeze=events.append,
        ),
        config_version="runtime-current",
        shutdown_timeout_seconds=2.0,
    )
    key = SchedulePointKey(at.date().isoformat(), SchedulePoint.CLOSE_QUOTES, "-")
    queries = UnifiedFreezeQueries(index, UnifiedFreezeDraftIndex(), records, clock)
    runtime.start()
    try:
        runtime._record_failure("refresh", "round_collection_timeout")
        runtime.submit_due(at)
        assert runtime.wait_idle(WAIT_IDLE_SECONDS)
        d25 = index.snapshot(Strategy.D25).formal
        assert d25 is not None
        assert not events
        assert runtime.status().cadence.schedule_points[key].status is SchedulePointStatus.RETRY_WAIT
        if failure != "settlement":
            assert queries.current(Strategy.TOMORROW).status == "not_ready"
            assert settlement.calls == []
        if failure in {"commit", "commit_after"}:
            assert index.is_sealed(Strategy.TOMORROW, at.date())
            assert (Strategy.TOMORROW.value, "seal:persistence_failed") in runtime.status().strategy_error_codes
        before = tuple(builds)
        clock.current = at + timedelta(milliseconds=999)
        runtime.submit_due(clock.current)
        assert runtime.wait_idle(WAIT_IDLE_SECONDS)
        assert tuple(builds) == before
        clock.current = at + timedelta(seconds=1)
        runtime.submit_due(clock.current)
        assert runtime.wait_idle(WAIT_IDLE_SECONDS)
        assert runtime.status().cadence.schedule_points[key].status is SchedulePointStatus.RETRY_WAIT
        clock.current = at + timedelta(seconds=3)
        runtime.submit_due(clock.current)
        assert runtime.wait_idle(WAIT_IDLE_SECONDS)
        assert runtime.status().cadence.schedule_points[key].status is SchedulePointStatus.COMPLETED
        assert index.snapshot(Strategy.D25).formal == d25
        formal = index.snapshot(Strategy.TOMORROW).formal
        assert formal is not None
        for view in (queries.current(Strategy.TOMORROW), queries.history(Strategy.TOMORROW, at.date())):
            assert view.status == "ready" and view.frozen
            assert view.content_hash == (formal.freeze.content_hash if view.view == "history" else None)
            assert view.freeze_version == formal.freeze.version
        if failure == "commit":
            assert len(attempts) == 2 and attempts[1] == formal
            assert attempts[0].committed_at == at
            assert formal.committed_at == at + timedelta(seconds=1)
            assert replace(attempts[0], committed_at=formal.committed_at) == formal
            assert builds.count(Strategy.TOMORROW) == 1
        if failure == "commit_after":
            assert len(attempts) == 1 and attempts[0] == formal
            assert formal.committed_at == at
            assert builds.count(Strategy.TOMORROW) == 1
        if failure == "settlement":
            assert builds.count(Strategy.TOMORROW) == before.count(Strategy.TOMORROW)
            assert len(settlement.calls) == 2
        clock.current = at + timedelta(seconds=31)
        runtime.submit_due(clock.current)
        assert runtime.wait_idle(WAIT_IDLE_SECONDS)
        assert index.snapshot(Strategy.TOMORROW).formal == formal
        assert runtime.status().settlement_completed_count == 1
        assert runtime.status().settlement_failure_count == (1 if failure == "settlement" else 0)
        assert sum(request.task is PipelineTask.CLOSE_QUOTES for request in market_refresh.task_requests) == 1
        assert builds.count(Strategy.D25) == 1
        assert not events
        assert {item.event.strategy for item in observations} == {Strategy.TOMORROW, Strategy.D25}
        issues = {issue.code: issue for issue in runtime.status().recent_errors}
        assert issues["refresh:round_collection_timeout"].recovery_status == "active"
        assert reviews.calls == []
        assert index.snapshot(Strategy.LONG).formal is None
    finally:
        runtime.stop(ShutdownDeadline.start(2))


@pytest.mark.parametrize("blocking_stage", ("local", "settlement"))
def test_close_retry_does_not_duplicate_inflight_work(blocking_stage: str) -> None:
    # Reuse the full scheduler fixture while holding local scoring across retry ticks.
    at = datetime(2026, 8, 11, 15, 5, tzinfo=SHANGHAI)
    clock, market_refresh, index = FixedClock(at), DataRefresh(), UnifiedFreezeIndex()
    started, release = threading.Event(), threading.Event()
    calls = []

    class Builder(Freezes):
        def build_local(self, request):
            calls.append(request.strategy)
            if blocking_stage == "local" and request.strategy is Strategy.TOMORROW:
                started.set()
                assert release.wait(3)
            return super().build_local(request)

    class Outcomes(Settlement):
        def settle(self, at):
            super().settle(at)
            if blocking_stage == "settlement":
                started.set()
                assert release.wait(3)

    settlement = Outcomes()
    runtime = SchedulerRuntime(
        RuntimeDependencies(
            control_pool=BoundedExecutor(
                worker_count=2,
                urgent_worker_count=1,
                queue_capacity=4,
                thread_name_prefix="test-control",
            ),
            clock=clock,
            calendar=TradingCalendar(),
            cadence=CadenceFixture(at),
            market_refresh=market_refresh,
            freezes=Builder(),
            reviews=SharedReviews(),
            index=index,
            observer=AsyncFreezeObserver((), capacity=4, thread_name="test-close-running"),
            sealing=Sealing(index),
            settlement=settlement,
            research_factory=NoopResearchRuntime,
            publish_freeze=lambda _event: None,
        ),
        config_version="runtime-current",
        shutdown_timeout_seconds=2.0,
    )
    runtime.start()
    try:
        runtime.submit_due(at)
        if blocking_stage == "settlement":
            assert runtime.wait_idle(WAIT_IDLE_SECONDS)
            clock.current = at + timedelta(seconds=1)
            runtime.submit_due(clock.current)
        assert started.wait(1)
        for seconds in (3, 8):
            clock.current = at + timedelta(seconds=seconds)
            runtime.submit_due(clock.current)
        release.set()
        assert runtime.wait_idle(WAIT_IDLE_SECONDS)
        assert calls.count(Strategy.TOMORROW) == 1
        assert index.snapshot(Strategy.TOMORROW).formal is not None
        assert sum(request.task is PipelineTask.CLOSE_QUOTES for request in market_refresh.task_requests) == 1
        if blocking_stage == "settlement":
            assert len(settlement.calls) == 1
            key = SchedulePointKey(at.date().isoformat(), SchedulePoint.CLOSE_QUOTES, "-")
            assert runtime.status().cadence.schedule_points[key].status is SchedulePointStatus.COMPLETED
    finally:
        release.set()
        runtime.stop(ShutdownDeadline.start(2))


@pytest.mark.parametrize("transition", ("session", "next_day", "fast_handoff"))
def test_close_receipt_lifetime_and_fast_handoff(tmp_path: Path, monkeypatch, transition: str) -> None:
    at = datetime(2026, 8, 11, 15, 5, tzinfo=SHANGHAI)
    clock, market_refresh, index = FixedClock(at), DataRefresh(), UnifiedFreezeIndex()
    cadence, settlement = CadenceFixture(at), Settlement()
    records = SQLiteFreezeRecords((tmp_path) / "freeze.sqlite3", sqlite_policy=SQLitePolicyFixture())
    records.initialize()
    freezers = tuple(
        ScoredFreezeCoordinator(
            index,
            records,
            clock,
            runtime_identity=FreezeRuntimeIdentity("config-current", "strategy-current"),
            strategy=strategy,
        )
        for strategy in (Strategy.TOMORROW, Strategy.D25)
    )
    runtime = _close_runtime(clock, cadence, index, FreezeAdapter(*freezers), settlement, market_refresh)
    if transition == "fast_handoff":
        lane = runtime._task_lanes[PipelineTask.CLOSE_QUOTES]  # noqa: SLF001
        offer = lane.offer

        def finish_before_offer_returns(scheduled):
            result = offer(scheduled)
            assert runtime.wait_idle(WAIT_IDLE_SECONDS)
            return result

        monkeypatch.setattr(lane, "offer", finish_before_offer_returns)
    runtime.start()
    try:
        runtime.submit_due(at)
        assert runtime.wait_idle(WAIT_IDLE_SECONDS)
        key = SchedulePointKey(at.date().isoformat(), SchedulePoint.CLOSE_QUOTES, "-")
        assert runtime.status().cadence.schedule_points[key].status is SchedulePointStatus.RETRY_WAIT
        if transition == "session":
            cadence.rotate_session(at, reason="controlled_rotation")
        clock.current = at + timedelta(seconds=1)
        runtime.submit_due(clock.current)
        assert runtime.wait_idle(WAIT_IDLE_SECONDS)
        assert runtime.status().cadence.schedule_points[key].status is SchedulePointStatus.COMPLETED
        if transition == "next_day":
            clock.current = at + timedelta(days=1)
            runtime.submit_due(clock.current)
            assert runtime.wait_idle(WAIT_IDLE_SECONDS)
            # An already-running scheduler first completes its next-day normal freeze point.
            clock.current += timedelta(seconds=1)
            runtime.submit_due(clock.current)
            assert runtime.wait_idle(WAIT_IDLE_SECONDS)
            for strategy in (Strategy.TOMORROW, Strategy.D25):
                formal = index.snapshot(strategy).formal
                assert formal is not None and formal.trade_date == clock.current.date()
            clock.current += timedelta(seconds=2)
            runtime.submit_due(clock.current)
            assert runtime.wait_idle(WAIT_IDLE_SECONDS)
        expected = 2 if transition == "next_day" else 1
        assert sum(request.task is PipelineTask.CLOSE_QUOTES for request in market_refresh.task_requests) == expected
        assert runtime.status().settlement_completed_count == expected
        assert len(settlement.calls) == expected
    finally:
        runtime.stop(ShutdownDeadline.start(2))


def _close_runtime(
    clock, cadence, index, sealing, settlement, market_refresh, *, tomorrow_ready=True,
    formal_strategies=frozenset({Strategy.TOMORROW, Strategy.D25}),
    freezes=None, observer=None,
):
    return SchedulerRuntime(
        RuntimeDependencies(
            control_pool=BoundedExecutor(
                worker_count=2,
                urgent_worker_count=1,
                queue_capacity=4,
                thread_name_prefix="test-control",
            ),
            clock=clock,
            calendar=TradingCalendar(),
            cadence=cadence,
            market_refresh=market_refresh,
            freezes=Freezes() if freezes is None else freezes,
            reviews=SharedReviews(),
            index=index,
            observer=observer if observer is not None else AsyncFreezeObserver(
                (), capacity=4, thread_name="test-close-transition",
            ),
            sealing=sealing,
            settlement=settlement,
            formal_freeze_strategies=formal_strategies,
            tomorrow_model_ready=tomorrow_ready,
            research_factory=NoopResearchRuntime,
            publish_freeze=lambda _event: None,
        ),
        config_version="runtime-current",
        shutdown_timeout_seconds=2.0,
    )


class _ClosePredictor:
    identity = "a" * 64

    def predict_probabilities(self, rows):
        return (ReturnProbabilities(0.06, 0.04, 0.9),) * len(rows)


@pytest.mark.parametrize("delay", (timedelta(), timedelta(microseconds=1), timedelta(hours=5)))
def test_close_limits_company_facts_before_market_and_candidate_filtering(delay, application_feature_factory):
    close = market_data.NOW.astimezone(SHANGHAI).replace(hour=15)
    observed = close + timedelta(hours=6)
    published = close + delay
    filing = BuildCompanyDocument(
        "case", "收到中国证监会立案告知书", "本公司收到证监会立案告知书〔2026〕调查1号。", at=published,
    )
    facts = BuildCompanyFacts((filing,), at=published)

    class Reader:
        def publication_version(self):
            return "a" * 64

        def read_document_links(self, codes, *, cancel_requested=None):
            return CompanyDocumentLinkSnapshot(self.publication_version(), ())

        def visit(self, codes, consume, *, cancel_requested=None):
            consume(facts)

    codes = ("600001", "600002")
    quotes = tuple(
        replace(
            _verified_feature(application_feature_factory(code, observed)).quote,
            source_time=close, received_time=observed, previous_close=10.59, volume=100_000.0,
        ) for code in codes
    )
    population = tuple(ListedSecurity(code, "普通股份", "main", date(1999, 1, 1), None, "fixture") for code in codes)
    _, _, _, service = BuildStaticPopulationFixture(
        quotes=quotes, population=population, company_evidence_reader=Reader(), wall_clock=lambda: observed,
    )
    assert service.research.cached(codes, include_structured=True)["600001"].corporate_risk_facts
    market = service.fetch_market_feature_batch(observed, force=True).features
    candidates = service.read_candidate_features(codes, observed, include_structured_research=True)
    for rows in (market, service.fetch_market_feature_batch(observed).features, candidates):
        by_code = {item.quote.code: item for item in rows}
        assert set(by_code) == set(codes)
        assert by_code["600002"].company_context is None
        company = by_code["600001"]
        assert company.quote.received_time == observed
        if delay:
            assert company.company_context is None
            assert "research_data_degraded" in company.quote.execution_restrictions
            assert all(item.evidence_type != "regulatory_filing" for item in company.evidence)
        else:
            assert company.company_context.facts == facts
            assert company.values["official_investigation_history"] == 1

    def model_inputs(rows):
        # Supply the model fixture's history only. Keep the actual company features and restrictions.
        return tuple(
            replace(_with_model_features(row, i), history_days=251, model_history_quality=ModelHistoryQuality())
            for i, row in enumerate(rows)
        )

    model = _close_model()
    policy = PolicyFixture()
    for strategy in (TomorrowNativeInput, D25NativeInput):
        native = strategy(
            trade_date=close.date(),
            phase="close_fallback",
            data_version="close",
            config_version="test",
            evaluated_at=observed,
            market_features=model_inputs(market),
            requested_codes=codes,
            candidate_features=model_inputs(candidates),
            preselect_max_age_seconds=30,
            score_max_age_seconds=30,
        )
        local = BuildScoredLocal(native, policy, sequence=1, runtime=ScoredProjectionInputs(model_scoring=model)).local
        formal = CommittedFreezeRecord(replace(local, is_formal=True), observed, "close_fallback")
        selected = {item.code for item in formal.freeze.items if item.selected}
        assert selected == (set(codes) if delay else {"600002"}), (native.strategy, local.filter_aggregates)


def _close_model():
    return BuildProfileScoring(
        "v2", BuildTestProfile(_D25Predictor("v2"), Strategy.D25), history_sessions=251, model_failure="", maintenance=None,
        tomorrow_target=PredictionTarget(Strategy.TOMORROW, 500), d25_target=PredictionTarget(Strategy.D25, 100),
        tomorrow_predictor=_ClosePredictor(),
    )


def _evidence_row(factory, code, position, source, received):
    row = _with_model_features(_verified_feature(factory(code, received)), position)
    return replace(
        row, quote=replace(row.quote, board=Board.MAIN, source_time=source, received_time=received, volume=100_000.0),
        history_days=251, model_history_quality=ModelHistoryQuality(),
    )


@pytest.mark.parametrize("strategy", (Strategy.TOMORROW, Strategy.D25))
def test_preclose_input_processed_at_close_has_no_closing_attachment(tmp_path, application_feature_factory, strategy):
    before = datetime(2026, 8, 11, 14, 59, tzinfo=SHANGHAI)
    clock, index = FixedClock(before), UnifiedFreezeIndex()
    row = _evidence_row(application_feature_factory, "600001", 0, before, before)
    dependencies = replace(
        FreezeDependencies(now=clock.now), model_scoring=_close_model(),
        research_audit_preparer=PrepareResearchAuditFactory,
    )
    fixture = BuildCycleFixture(MarketFixture((row,)), config_version="test", freeze_build=dependencies)
    PrimeScoringCache(fixture, before)
    request = CycleRequestFixture(before, strategy=strategy, phase="afternoon")
    fixture.market_inputs.refresh(request)
    local = fixture.freezes.build_local(request)
    assert local is not None
    published = index.publish(local, expected_version=None)
    assert published.accepted and published.event is not None
    queued = FreezeObservation(published.event, None, fixture.freezes.research_audit_factory(local.version))
    clock.current += timedelta(minutes=1)
    paths = DataPaths(tmp_path)
    records = SQLiteFreezeRecords(paths.recommendation("v2") / "freeze.sqlite3", sqlite_policy=SQLitePolicyFixture())
    records.initialize()
    coordinator = ScoredFreezeCoordinator(
        index, records, clock, strategy=strategy,
        runtime_identity=FreezeRuntimeIdentity("test", dependencies.policy.strategy_version),
    )
    assert coordinator.freeze_scheduled().status == f"{strategy.value}_closing_evidence_pending"
    assert records.load(strategy, before.date()) is None
    traces = SQLiteFreezeTraceIndex(paths.research("v2"), sqlite_policy=SQLitePolicyFixture())
    traces.record(queued.materialize())
    event = traces.get(local.version, trade_date=before.date())
    assert event is not None and event.research_audit.input_observed_at == before
    assert event.replay_digest is None and not list((paths.research("v2") / "replay").glob("*.bin"))


@pytest.mark.parametrize("short_calendar", (False, True))
def test_close_preserves_both_quote_batches_for_cli_without_candidate(
    tmp_path, application_feature_factory, capsys, short_calendar,
):
    close = datetime(2026, 12, 28, 15, tzinfo=SHANGHAI) if short_calendar else datetime(2026, 8, 11, 15, tzinfo=SHANGHAI)
    collected = close + timedelta(seconds=30)
    received = close + timedelta(seconds=35)
    clock, index = FixedClock(received), UnifiedFreezeIndex()
    paths = DataPaths(tmp_path)
    records = SQLiteFreezeRecords(paths.recommendation("v2") / "freeze.sqlite3", sqlite_policy=SQLitePolicyFixture())
    records.initialize()
    traces = SQLiteFreezeTraceIndex(paths.research("v2"), sqlite_policy=SQLitePolicyFixture())
    observer = AsyncFreezeObserver((traces.record,), capacity=4, prepare=FreezeObservation.materialize)

    class Market(MarketFixture):
        def fetch_market_features(self, *args, **kwargs):
            return tuple(
                replace(row, quote=replace(row.quote, received_time=collected))
                for row in super().fetch_market_features(*args, **kwargs)
            )

        def fetch_market_feature_batch(self, *args, **kwargs):
            batch = super().fetch_market_feature_batch(*args, **kwargs)
            quotes = tuple(row.quote for row in batch.features)
            # One supplier row does not enter the eligible population or the directed batch.
            return replace(batch, raw_quotes=(*quotes, replace(quotes[0], code="600003", is_st=True)))

    rows = tuple(
        _evidence_row(application_feature_factory, code, i, close, received)
        for i, code in enumerate(("600001", "600002"))
    )
    adopted = close - timedelta(hours=2)
    dependencies = replace(
        FreezeDependencies(now=clock.now), model_scoring=_close_model(),
        research_audit_preparer=partial(
            PrepareResearchAuditFactory, adoption=lambda: CompanyAdoption("c" * 64, adopted, adopted),
            reference=lambda: "d" * 64,
        ),
    )
    if short_calendar:
        calendar = tuple(date(2026, 12, n) for n in (25, 28, 29, 30, 31))
        quality = ModelQuality(
            close - timedelta(days=3), calendar[0], date(2026, 12, 24),
            ProbabilityCalibration("fixed_negative", -0.18, -1.2, 1.0, 100, 25, 0.25, False),
            date(2026, 11, 20), date(2026, 12, 23), 100, 0.26, 0.20, True,
        )
        dependencies = replace(
            dependencies, open_dates=lambda: calendar,
            loaded_models=(
                LoadedForecastModel(Strategy.TOMORROW, _ClosePredictor.identity, quality),
                LoadedForecastModel(Strategy.D25, _D25Predictor.model_hash, quality),
            ),
        )
    fixture = BuildCycleFixture(Market(rows), config_version="test", freeze_build=dependencies)
    strategies = (Strategy.TOMORROW, Strategy.D25)
    sealing = FreezeAdapter(*(
        ScoredFreezeCoordinator(
            index, records, clock, strategy=strategy,
            runtime_identity=FreezeRuntimeIdentity("test", dependencies.policy.strategy_version),
        ) for strategy in strategies
    ))
    runtime = _close_runtime(
        clock, CadenceFixture(received), index, sealing, Settlement(), fixture.market_inputs,
        freezes=fixture.freezes, observer=observer,
    )
    runtime.start()
    try:
        runtime.submit_due(received)
        assert runtime.wait_idle(WAIT_IDLE_SECONDS)
        saved = [records.load(strategy, close.date()) for strategy in strategies]
        assert all(record and record.commit_kind == "close_fallback" for record in saved)
        if short_calendar:
            for record, model, expected in zip(saved, dependencies.loaded_models, ((calendar[2],), ()), strict=True):
                use = record.freeze.model_use
                assert use is not None and use.model_hash == model.model_hash and use.prediction_dates == expected
            calendar += (date(2027, 1, 4), date(2027, 1, 5))
            assert PredictionDates(Strategy.D25, close.date(), dependencies.open_dates()) == calendar[3:]
        clock.current += timedelta(minutes=1)
        runtime.submit_due(clock.current)
        assert runtime.wait_idle(WAIT_IDLE_SECONDS)
        reopened = SQLiteFreezeRecords(paths.recommendation("v2") / "freeze.sqlite3", sqlite_policy=SQLitePolicyFixture())
        assert saved == [reopened.load(strategy, close.date()) for strategy in strategies]
    finally:
        assert runtime.stop(ShutdownDeadline.start(2)).completed
    assert observer.status().consumer_failure_count == 0

    def read_audits():
        assert Main([
            "--config", str(RuntimeSettingsFixture().config_path), "research-company-replay",
            "--evidence-dir", str(tmp_path), "--audit-dates", close.date().isoformat(),
        ]) == 1
        report = json.loads(capsys.readouterr().out)
        assert report["status"] == "historical_data_insufficient" and report["diagnostics"] is None
        missing = [audit for audit in report["input_audits"] if audit["profile"] != "v2"]
        assert len(missing) == 6 and all(row["failure_reasons"] == ["freeze_missing"] for row in missing)
        return [audit for audit in report["input_audits"] if audit["profile"] == "v2"]

    audits = read_audits()
    for audit, record in zip(audits, saved, strict=True):
        assert audit["commit_kind"] == "close_fallback" and audit["committed_at"] == received.isoformat()
        expected_gaps = ["model_adopted_after_close"] if short_calendar else ["model_use_missing"]
        assert audit["seats"] == 2 and audit["model_evidence_gaps"] == expected_gaps
        if short_calendar:
            tomorrow = record.strategy is Strategy.TOMORROW
            assert audit["prediction_dates"] == (["2026-12-29"] if tomorrow else [])
            assert ("frozen_prediction_dates_missing" in audit["strict_close_gaps"]) is (not tomorrow)
        assert audit["strategy"] == record.strategy.value and audit["freeze_hash"] == record.freeze.content_hash
        event = traces.get(record.freeze.version.removesuffix(":formal"), trade_date=close.date())
        assert event is not None and event.replay_digest == audit["replay_digest"]
        assert event.event_hash == audit["local_event_hash"]
        raw = ReadReplayCapture(paths.research("v2"), close.date(), audit["replay_digest"])
        assert {q.code: q.received_time for q in raw.market_quotes} == dict.fromkeys(
            ("600001", "600002", "600003"), collected,
        )
        assert {q.code: q.received_time for q in raw.directed_quotes} == dict.fromkeys(("600001", "600002"), received)
        assert audit["replay_issue"] is None, audit
        assert {"fallback_record_not_strict", "supplier_batch_after_close"} <= set(audit["strict_close_gaps"])
        assert audit["live_market_collection"] == "no_provisional_quotes"
        assert "fallback_check" not in audit
        for batch, count, at in (("market", 3, collected), ("directed", 2, received)):
            timing = audit["replay_quotes"][batch]
            assert timing["source_at_close"] == timing["received_after_close"] == count
            assert timing["first_receipt"] == timing["last_receipt"]
            assert datetime.fromisoformat(timing["first_receipt"]) == at

    # A missing or unreadable attachment must not erase the formal record or imply verified inputs.
    first, second = (paths.research("v2") / "replay" / f"{close.date()}-{row['replay_digest']}.bin" for row in audits)
    first.rename(first.with_suffix(".missing"))
    second.write_bytes(b"broken")
    for old, new, issue in zip(audits, read_audits(), ("replay_capture_missing", "replay_capture_invalid"), strict=True):
        assert new["record_hash"] == old["record_hash"] and new["replay_digest"] == old["replay_digest"]
        assert new["replay_issue"] == issue and issue in new["strict_close_gaps"]
        assert new["replay_quotes"] is None and new["live_market_collection"] == "unverified"


@pytest.mark.parametrize(
    "excluded,scenario",
    (
        (999, "late"), (1000, "late"), (1000, "ready"), (1000, "missing"),
        (1000, "provisional"), (1000, "stuck"), (1000, "confirmed"),
    ),
)
def test_close_retry_uses_security_coverage_across_market_row_threshold(
    application_feature_factory, monkeypatch, excluded, scenario,
):
    close = datetime(2026, 11, 10, 15, tzinfo=SHANGHAI)
    at = close + timedelta(seconds=10)
    clock, index = FixedClock(at), UnifiedFreezeIndex()
    code = "601234"
    feature = _with_model_features(_verified_feature(application_feature_factory(code, at)), 0)
    ready = replace(feature.quote, source_time=at, volume=100_000.0)
    early = replace(ready, source_time=close - timedelta(seconds=1))
    if scenario in ("provisional", "stuck", "confirmed"):
        early = replace(ready, source_time=close, price=11.99, amount=299_900_000.0)
    others = tuple(replace(ready, code=str(600000 + i), name="ST样本", is_st=True) for i in range(excluded))
    first = (*others, ready if scenario == "ready" else early)
    if scenario == "confirmed":
        ready = replace(ready, source_time=close, received_time=close + timedelta(seconds=30))
    later = (*others, early if scenario in ("missing", "stuck") else ready)
    batches = [first] * (5 if scenario == "confirmed" else 1)
    source = market_data.SequenceMarketClient(batches + [later] * 6)
    backup = market_data.CountingMarketClient(())
    directed = Mock(spec=market_data.StaticTencentClient)
    gateway = MarketDataGateway(
        source, backup, directed, minimum_market_rows=1000,
        circuit_breaker_failures=3, circuit_breaker_seconds=60, wall_clock=clock.now,
    )
    # Keep the real market merge, static filter, quote cache and candidate plan.
    # Only the target belongs to the fixture's published eligible population.
    monkeypatch.setattr(market_data, "NOW", close)
    reference = PreparedFixture(close, (ListedSecurity(code, "普通股份", "main", date(1999, 1, 1), None, "fixture"),))
    references = PublishedReferences(lambda: reference, lambda: reference.identity, lambda _: (), max_age_seconds=86400)
    bar = market_data.BuildHistoryBars()[0]
    history_dates = tuple(day for day in reference.open_dates if day < close.date())[-61:]
    history = market_data.CountingHistoryClient(tuple(replace(bar, trade_date=day.isoformat()) for day in history_dates))
    candidate_reads = []

    class Features:
        def build(self, quotes, histories, observed_at, **kwargs):
            if "cross_section_reference" in kwargs:
                candidate_reads.append(tuple(row.code for row in quotes))
            return tuple(replace(
                feature, observed_at=observed_at, history_days=251,
                quote=replace(
                    ready, code=row.code, source=row.source, source_time=row.source_time,
                    received_time=row.received_time, price=row.price, amount=row.amount,
                ),
            ) for row in quotes)

    market = market_data.BuildMarketService(
        gateway, history, Features(), published_references=references, wall_clock=clock.now,
    )
    model = _close_model()
    fixture = BuildCycleFixture(
        market, config_version="test", freeze_build=replace(FreezeDependencies(now=clock.now), model_scoring=model),
    )
    sealing = Sealing(index)
    runtime = _close_runtime(
        clock, CadenceFixture(at), index, sealing, Settlement(), fixture.market_inputs, freezes=fixture.freezes,
    )
    runtime.start()
    try:
        for offset in range(61):
            clock.current = at + timedelta(seconds=offset)
            runtime.submit_due(clock.current)
            assert runtime.wait_idle(WAIT_IDLE_SECONDS)
            if offset == 0 and scenario != "ready":
                assert not sealing.close_fallback_calls and source.calls == 1
        directed.fetch_quotes.assert_not_called()
        assert backup.calls == 0
        if scenario in ("missing", "stuck"):
            assert 2 <= source.calls <= 6 and not sealing.close_fallback_calls and not candidate_reads
            assert all(index.snapshot(strategy).formal is None for strategy in (Strategy.TOMORROW, Strategy.D25))
            return
        for strategy in (Strategy.TOMORROW, Strategy.D25):
            formal = index.snapshot(strategy).formal
            assert formal is not None
            assert [
                (item.quote.code, item.quote.source_time, item.quote.price, item.quote.amount) for item in formal.freeze.items
            ] == [(code, ready.source_time, ready.price, ready.amount)]
        assert len(sealing.close_fallback_calls) == 2 and set(candidate_reads) == {(code,)}
        assert len(gateway.fetch_market(observed_at=clock.current, force=True).quotes) == excluded + 1
        assert source.calls == (1 if scenario == "ready" else len(batches) + 1)
    finally:
        runtime.stop(ShutdownDeadline.start(5))


@pytest.mark.parametrize("scenario", ("ready", "late", "still_missing", "excluded", "business_empty"))
def test_close_waits_for_unresolved_market_quotes_before_fixing_either_list(application_feature_factory, scenario):
    close = datetime(2026, 8, 11, 15, tzinfo=SHANGHAI)
    at = close + timedelta(seconds=10)
    clock, index = FixedClock(at), UnifiedFreezeIndex()
    rows = []
    for position, code in enumerate(("600001", "600002")):
        feature = _with_model_features(_verified_feature(application_feature_factory(code, at)), position)
        rows.append(replace(
            feature,
            quote=replace(feature.quote, volume=100_000.0, source_time=close),
            history_days=251,
            model_history_quality=ModelHistoryQuality(),
        ))
    first, peer = rows
    if scenario != "ready":
        first = replace(first, quote=replace(
            first.quote,
            source_time=close - timedelta(seconds=1),
            is_st=scenario in {"excluded", "business_empty"},
        ))
    if scenario == "business_empty":
        peer = replace(peer, quote=replace(peer.quote, is_suspended=True))
    market = MarketFixture((first, peer))
    fixture = BuildCycleFixture(
        market, config_version="test", freeze_build=replace(FreezeDependencies(now=clock.now), model_scoring=_close_model()),
    )
    sealing = Sealing(index)
    runtime = _close_runtime(
        clock,
        CadenceFixture(at),
        index,
        sealing,
        Settlement(),
        fixture.market_inputs,
        freezes=fixture.freezes,
    )
    strategies = (Strategy.TOMORROW, Strategy.D25)
    runtime.start()
    try:
        for milliseconds in (0, 999, 1000, 3000, 8000, 18000, 48000, 60000):
            clock.current = at + timedelta(milliseconds=milliseconds)
            if scenario == "late" and milliseconds == 1000:
                market._features = tuple(rows)
            runtime.submit_due(clock.current)
            assert runtime.wait_idle(WAIT_IDLE_SECONDS)
            if milliseconds < 1000:
                assert market.market_fetch_count == 1
                if scenario in {"late", "still_missing"}:
                    assert not sealing.close_fallback_calls
                    assert all(index.snapshot(strategy).formal is None for strategy in strategies)
        if scenario == "still_missing":
            assert 2 <= market.market_fetch_count <= 6
            assert not sealing.close_fallback_calls
            return
        assert market.market_fetch_count == (2 if scenario == "late" else 1)
        assert len(sealing.close_fallback_calls) == 2
        expected = {"600001", "600002"}
        if scenario == "excluded":
            expected = {"600002"}
        elif scenario == "business_empty":
            expected = set()
        for strategy in strategies:
            formal = index.snapshot(strategy).formal
            assert formal is not None and formal.commit_kind == "close_fallback"
            assert {item.code for item in formal.freeze.items} == expected
            assert all(item.quote.source_time == close for item in formal.freeze.items)
    finally:
        runtime.stop(ShutdownDeadline.start(5))


@pytest.mark.parametrize("scenario", ("late", "mixed", "still_missing", "late_candidate", "missing_candidate", "ready"))
def test_close_rebuild_reacquires_unverified_input_with_backoff(application_feature_factory, scenario):
    at = datetime(2026, 8, 11, 15, 0, 10, tzinfo=SHANGHAI)
    clock, index = FixedClock(at), UnifiedFreezeIndex()
    close = at - timedelta(seconds=10)
    feature = _verified_feature(application_feature_factory("600001", at))
    ready = replace(feature, quote=replace(feature.quote, volume=100000.0, source_time=close))
    early = replace(ready, quote=replace(ready.quote, source_time=close - timedelta(seconds=1)))

    class Market(MarketFixture):
        def read_candidate_features(self, *args, **kwargs):
            features = super().read_candidate_features(*args, **kwargs)
            if scenario == "missing_candidate" and len(self.candidate_reads) == 1:
                return ()
            return (early,) if scenario == "late_candidate" and len(self.candidate_reads) == 1 else features

    model = ModelScoringRouter("v2", {
        Strategy.TOMORROW: TomorrowProbabilityCapability(
            V2_TOMORROW_PLAN, _ClosePredictor(), PredictionTarget(Strategy.TOMORROW, 500),
        ),
    })
    market = Market((early if scenario in {"late", "still_missing"} else ready,))
    if scenario == "mixed":
        excluded = _verified_feature(application_feature_factory("600002", at))
        market._features = (early, replace(excluded, quote=replace(excluded.quote, is_st=True, source_time=close)))
    fixture = BuildCycleFixture(
        market, config_version="test", freeze_build=replace(FreezeDependencies(now=clock.now), model_scoring=model),
    )
    sealing = Sealing(index)
    runtime = _close_runtime(
        clock, CadenceFixture(at), index, sealing, Settlement(), fixture.market_inputs,
        formal_strategies=frozenset({Strategy.TOMORROW}), freezes=fixture.freezes,
    )
    runtime.start()
    try:
        for offset in range(61):
            clock.current = at + timedelta(seconds=offset)
            runtime.submit_due(clock.current)
            assert runtime.wait_idle(WAIT_IDLE_SECONDS)
            if offset == 0 and scenario != "ready":
                assert index.snapshot(Strategy.TOMORROW).formal is None
                reason = "transient_invalid_empty" if scenario == "mixed" else "tomorrow_closing_evidence_pending"
                assert runtime.status().last_error_code == f"freeze:{reason}"
            if scenario in {"late", "mixed"}:
                market._features = (ready,)
        formal = index.snapshot(Strategy.TOMORROW).formal
        if scenario == "still_missing":
            assert formal is None and not sealing.close_fallback_calls
            assert 2 <= market.market_fetch_count <= 6
        else:
            assert formal is not None and formal.freeze.items[0].quote.source_time == close
            assert len(sealing.close_fallback_calls) == 1
            expected = 1 if scenario == "ready" else 2
            assert market.market_fetch_count == expected
            assert len(market.candidate_reads) == (1 if scenario in {"late", "mixed"} else expected)
    finally:
        runtime.stop(ShutdownDeadline.start(5))


def test_late_tomorrow_evidence_does_not_rebuild_formal_d25():
    at = datetime(2026, 8, 11, 15, 0, 10, tzinfo=SHANGHAI)
    clock, index = FixedClock(at), UnifiedFreezeIndex()
    market, sealing = DataRefresh(), Sealing(index)

    class DelayedTomorrow(Freezes):
        def build_local(self, request):
            if request.strategy is Strategy.TOMORROW and market.calls.count(Strategy.TOMORROW) == 1:
                raise FreezeUnavailableError("tomorrow_closing_evidence_pending")
            return super().build_local(request)

    runtime = _close_runtime(clock, CadenceFixture(at), index, sealing, Settlement(), market, freezes=DelayedTomorrow())
    runtime.start()
    try:
        runtime.submit_due(at)
        assert runtime.wait_idle(WAIT_IDLE_SECONDS)
        original = index.snapshot(Strategy.D25).formal
        assert original is not None and index.snapshot(Strategy.TOMORROW).formal is None
        for offset in (1, 3):
            clock.current = at + timedelta(seconds=offset)
            runtime.submit_due(clock.current)
            assert runtime.wait_idle(WAIT_IDLE_SECONDS)
        assert index.snapshot(Strategy.TOMORROW).formal is not None
        assert index.snapshot(Strategy.D25).formal is original
        assert market.calls.count(Strategy.D25) == 1
        assert sum(request.task is PipelineTask.CLOSE_QUOTES for request in market.task_requests) == 2
        assert [strategy for strategy, _, _ in sealing.close_fallback_calls] == [Strategy.D25, Strategy.TOMORROW]
    finally:
        runtime.stop(ShutdownDeadline.start(5))


@pytest.mark.parametrize("cancel_after_close_refresh", (False, True))
def test_close_refresh_recovers_only_the_cancelled_market_calculation(cancel_after_close_refresh: bool) -> None:
    close = datetime(2026, 8, 11, 15, 0, tzinfo=SHANGHAI)
    clock, index = FixedClock(close - timedelta(seconds=1)), UnifiedFreezeIndex()

    def refresh_close() -> None:
        clock.current = close + timedelta(seconds=1)
        runtime.submit_due(clock.current)
        assert runtime.wait_idle(WAIT_IDLE_SECONDS)

    class CancelledMarket(DataRefresh):
        def refresh_task(self, request):
            if request.task is PipelineTask.FULL_MARKET:
                if cancel_after_close_refresh:
                    refresh_close()
                raise DataRefreshUnavailableError("market_feature_calculation_cancelled")
            return super().refresh_task(request)

    market = CancelledMarket()
    runtime = _close_runtime(clock, CadenceFixture(close), index, Sealing(index), Settlement(), market)
    runtime.start()
    try:
        runtime._record_failure("refresh", "round_collection_timeout")
        runtime._record_failure("refresh", "other_failure", task=PipelineTask.FULL_MARKET)
        runtime._record_failure("refresh", "market_feature_calculation_cancelled", task=PipelineTask.CANDIDATE_QUOTES)
        task = ScheduledPipelineTask(
            PipelineTask.FULL_MARKET, clock.current, MarketPhase.BEFORE_CLOSE, session=runtime._session.capture()
        )
        runtime._execute_pipeline_task(task)
        if not cancel_after_close_refresh:
            assert all(issue.recovery_status == "active" for issue in runtime.status().recent_errors)
            refresh_close()
        status = runtime.status()
        assert status.refresh_failure_count == 4
        assert sum(item.task is PipelineTask.CLOSE_QUOTES for item in market.task_requests) == 1
        assert {(item.code, item.task) for item in status.recent_errors if item.recovery_status == "active"} == {
            ("refresh:round_collection_timeout", None),
            ("refresh:other_failure", PipelineTask.FULL_MARKET),
            ("refresh:market_feature_calculation_cancelled", PipelineTask.CANDIDATE_QUOTES),
        }
        (recovered,) = (item for item in status.recent_errors if item.recovery_status == "recovered")
        assert recovered.task is PipelineTask.FULL_MARKET
        assert recovered.count == 1
        assert recovered.resolved_at == clock.current
    finally:
        assert runtime.stop(ShutdownDeadline.start(2)).completed


def test_close_refresh_does_not_resolve_previous_day_or_accept_another_task() -> None:
    close = datetime(2026, 8, 11, 15, 0, tzinfo=SHANGHAI)
    clock, index = FixedClock(close - timedelta(days=1)), UnifiedFreezeIndex()

    class WrongTaskOnce(DataRefresh):
        def refresh_task(self, request):
            outcome = super().refresh_task(request)
            if request.task is PipelineTask.CLOSE_QUOTES and len(self.task_requests) == 1:
                return replace(outcome, task=PipelineTask.FULL_MARKET)
            return outcome

    runtime = _close_runtime(clock, CadenceFixture(close), index, Sealing(index), Settlement(), WrongTaskOnce())
    runtime.start()
    try:
        runtime._record_failure("refresh", "market_feature_calculation_cancelled", task=PipelineTask.FULL_MARKET)
        clock.current = close
        runtime.submit_due(close)
        assert runtime.wait_idle(WAIT_IDLE_SECONDS)
        assert runtime.status().last_error_code == "refresh:close_input_task_mismatch"
        assert index.snapshot(Strategy.TOMORROW).formal is None
        clock.current += timedelta(seconds=1)
        runtime.submit_due(clock.current)
        assert runtime.wait_idle(WAIT_IDLE_SECONDS)
        status = runtime.status()
        assert status.last_error_code == "refresh:market_feature_calculation_cancelled"
        assert {issue.task: issue.recovery_status for issue in status.recent_errors} == {
            PipelineTask.FULL_MARKET: "active",
            PipelineTask.CLOSE_QUOTES: "recovered",
        }
    finally:
        assert runtime.stop(ShutdownDeadline.start(2)).completed


@pytest.mark.parametrize("scenario", ("missing", "eligible", "shadow", "restore_conflict"))
def test_freeze_point_follows_formal_record_and_preserves_close_recovery(tmp_path, scenario):
    close = datetime(2026, 8, 11, 15, 0, tzinfo=SHANGHAI)
    clock, index = FixedClock(close), UnifiedFreezeIndex()
    records = SQLiteFreezeRecords(tmp_path / "freeze.sqlite3", sqlite_policy=SQLitePolicyFixture())
    records.initialize()
    tomorrow, d25 = Strategy.TOMORROW, Strategy.D25
    original = CommittedFreezeRecord(FormalScoredFreeze(BuildScoredFreeze(d25)), close, "scheduled")
    records.commit(original)
    if scenario == "eligible":
        assert index.publish(BuildScoredFreeze(tomorrow), expected_version=None).accepted
    if scenario == "restore_conflict":
        records.commit(CommittedFreezeRecord(FormalScoredFreeze(BuildScoredFreeze(tomorrow)), close, "scheduled"))
        other = CommittedFreezeRecord(FormalScoredFreeze(BuildScoredFreeze(tomorrow, sequence=3)), close, "scheduled")
        assert index.restore_formal(other)
    sealing = FreezeAdapter(*(
        ScoredFreezeCoordinator(
            index, records, clock, runtime_identity=FreezeRuntimeIdentity("config-current", "strategy-current"),
            strategy=strategy, production_authority=strategy is d25 or scenario != "shadow",
        )
        for strategy in (tomorrow, d25)
    ))
    settlement, market_refresh = Settlement(), DataRefresh()
    runtime = _close_runtime(
        clock, CadenceFixture(close - timedelta(seconds=1)), index, sealing, settlement, market_refresh,
        formal_strategies=frozenset({d25} if scenario == "shadow" else {tomorrow, d25}),
    )
    key = SchedulePointKey(close.date().isoformat(), SchedulePoint.AFTERNOON_FREEZE, tomorrow.value)
    runtime.start()
    try:
        runtime.submit_due(close)
        assert runtime.wait_idle(WAIT_IDLE_SECONDS)
        status = runtime.status()
        assert index.snapshot(d25).formal == records.load(d25, close.date()) == original
        assert status.freeze_completed_count == (2 if scenario == "eligible" else 1)
        if scenario == "missing":
            assert status.cadence.schedule_points[key].status is SchedulePointStatus.MISSED
            assert (tomorrow.value, "seal:no_eligible_freeze") in status.strategy_error_codes
            assert records.load(tomorrow, close.date()) is None
            clock.current += timedelta(seconds=1)
            runtime.submit_due(clock.current)
            assert runtime.wait_idle(WAIT_IDLE_SECONDS)
            restored = records.load(tomorrow, close.date())
            assert restored is not None and restored.commit_kind == "close_fallback"
            assert index.snapshot(tomorrow).formal == restored
            assert index.snapshot(d25).formal == original
        elif scenario == "restore_conflict":
            assert status.cadence.schedule_points[key].status is SchedulePointStatus.RETRY_WAIT
            assert (tomorrow.value, "seal:index_restore_conflict") in status.strategy_error_codes
            assert index.snapshot(tomorrow).formal == other
            assert records.load(tomorrow, close.date()).freeze.sequence == 1
        else:
            assert status.cadence.schedule_points[key].status is SchedulePointStatus.COMPLETED
            assert status.seal_failure_count == 0
            record = records.load(tomorrow, close.date())
            if scenario == "eligible":
                assert record is not None and record.commit_kind == "scheduled"
            else:
                assert record is None and index.snapshot(tomorrow).formal is None
                clock.current = close + timedelta(minutes=10)
                runtime.submit_due(clock.current)
                assert runtime.wait_idle(WAIT_IDLE_SECONDS)
                assert settlement.calls == [clock.current]
                assert not any(req.strategy is tomorrow and req.phase == "close_fallback" for req in market_refresh.requests)
    finally:
        assert runtime.stop(ShutdownDeadline.start(2)).completed


@pytest.mark.parametrize("has_shadow_snapshot", (False, True))
def test_after_close_start_settles_with_shadow_head(has_shadow_snapshot):
    at = datetime(2026, 8, 11, 15, 10, tzinfo=SHANGHAI)
    clock, index = FixedClock(at), UnifiedFreezeIndex()
    tomorrow, d25 = Strategy.TOMORROW, Strategy.D25
    formal = CommittedFreezeRecord(FormalScoredFreeze(BuildScoredFreeze(d25)), at, "scheduled")
    assert index.restore_formal(formal)
    if has_shadow_snapshot:
        source = BuildScoredFreeze(tomorrow)
        versions = (*source.input_versions, ("execution_mode", "shadow"), ("production_authority", "false"))
        shadow = replace(source, items=(), input_versions=versions)
        assert index.publish(shadow, expected_version=None).accepted
    market_refresh, settlement, sealing = DataRefresh(), Settlement(), Sealing(index)
    runtime = _close_runtime(
        clock, CadenceFixture(at), index, sealing, settlement, market_refresh,
        formal_strategies=frozenset({tomorrow, d25} if has_shadow_snapshot else {d25}),
    )
    runtime.start()
    try:
        for _ in range(3):
            runtime.submit_due(clock.current)
            assert runtime.wait_idle(WAIT_IDLE_SECONDS)
            clock.current += timedelta(seconds=10)
        assert len(settlement.calls) == 1
        assert not sealing.close_fallback_calls
        assert not any(req.strategy is tomorrow and req.phase == "close_fallback" for req in market_refresh.requests)
        assert index.snapshot(tomorrow).formal is None
        assert index.snapshot(d25).formal == formal
    finally:
        assert runtime.stop(ShutdownDeadline.start(2)).completed


@pytest.mark.parametrize("existing", (False, True))
def test_close_settlement_waits_for_benchmark_independently_of_due_targets(tmp_path, application_feature_factory, existing):
    at = datetime(2026, 8, 11, 15, 10, tzinfo=SHANGHAI)
    clock, index = FixedClock(at), UnifiedFreezeIndex()
    policy = SQLitePolicyFixture()
    records = SQLiteFreezeRecords(tmp_path / "freeze.sqlite3", sqlite_policy=policy)
    records.initialize()
    evidence = SQLiteOutcomeEvidenceIndex(tmp_path, records, sqlite_policy=policy)
    trade_date = at.date().isoformat()
    if existing:
        evidence.record_benchmark_return(BenchmarkReturn(trade_date, 1.25), observed_at=at)

    class ClosingMarket:
        def __init__(self):
            self.fetch_count = 0

        def fetch_market_features(self, observed_at, *, force):
            self.fetch_count += 1
            assert force and not existing
            quoted_at = at.replace(hour=14, minute=59) if self.fetch_count <= 2 else observed_at
            return (application_feature_factory("600001", quoted_at),)

        def read_outcome_bars(self, codes, observed_at):
            pytest.fail("no frozen outcome targets in this evidence store")

    market = ClosingMarket()
    settlement = OutcomeSettlementAdapter(
        market,
        OutcomeSettlementService(market, evidence, evidence, session_distance=lambda start, end: 0),
    )
    runtime = _close_runtime(clock, CadenceFixture(at), index, Sealing(index), settlement, DataRefresh())
    key = SchedulePointKey(trade_date, SchedulePoint.CLOSE_QUOTES, "-")
    runtime.start()
    try:
        runtime.submit_due(at)
        assert runtime.wait_idle(WAIT_IDLE_SECONDS)
        for attempt in range(1, 2 if existing else 4):
            clock.current += timedelta(seconds=10)
            runtime.submit_due(clock.current)
            assert runtime.wait_idle(WAIT_IDLE_SECONDS)
            if not existing and attempt < 3:
                status = runtime.status()
                assert status.cadence.schedule_points[key].status is SchedulePointStatus.RETRY_WAIT
                assert status.settlement_completed_count == 0
                assert status.recent_errors[-1].code == "settlement:settlement_inputs_pending"
                assert evidence.benchmark_return(trade_date) is None
        assert runtime.status().cadence.schedule_points[key].status is SchedulePointStatus.COMPLETED
        clock.current += timedelta(seconds=10)
        runtime.submit_due(clock.current)
        assert runtime.wait_idle(WAIT_IDLE_SECONDS)
        assert runtime.status().settlement_completed_count == 1
        assert market.fetch_count == (0 if existing else 3)
        assert evidence.benchmark_return(trade_date) == BenchmarkReturn(trade_date, 1.25 if existing else 3.0)
    finally:
        assert runtime.stop(ShutdownDeadline.start(2)).completed
