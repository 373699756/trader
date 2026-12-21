from __future__ import annotations

import time
from dataclasses import replace
from datetime import datetime, timedelta
from pathlib import Path

import pytest

from tests.helpers.recommendation.publication.freeze_identity import BuildScoredFreeze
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
from tests.helpers.shared.configuration import SQLitePolicyFixture
from trader.download.application.read_published_history import ReadPublishedHistoryUseCase
from trader.download.infra.published_history_snapshot import SQLitePublishedHistorySnapshot
from trader.infra.settings.models import HistoryPreloadSettings
from trader.infra.shutdown import ShutdownDeadline
from trader.infra.workers import BoundedExecutor
from trader.recommendation.application.pipeline.data_source.source_quality import FailureCode
from trader.recommendation.application.pipeline.freeze_publish.freeze_observers import AsyncFreezeObserver
from trader.recommendation.application.pipeline.freeze_publish.snapshot_publisher import (
    UnifiedFreezeIndex,
    UnifiedProfilePair,
)
from trader.recommendation.application.ports.market_data import MarketDataPendingError
from trader.recommendation.application.ports.runtime import (
    DataRefreshPendingError,
    DataRefreshUnavailableError,
    RefreshOutcome,
    SettlementUnavailableError,
)
from trader.recommendation.application.runtime.cadence import PipelineTask, SchedulePointKey, SchedulePointStatus
from trader.recommendation.application.runtime.runtime_dependencies import RuntimeDependencies
from trader.recommendation.application.runtime.schedule import SHANGHAI, SchedulePoint
from trader.recommendation.application.runtime.scheduler_runtime import SchedulerRuntime
from trader.recommendation.domain.publication.freeze_identity import CommittedFreezeRecord
from trader.recommendation.domain.publication.models import ScoredHeadGap, Strategy
from trader.recommendation.infra.market_data.published_history_cache import PublishedHistoryCache
from trader.recommendation.infra.market_data.shared_history_projection import SharedHistoryProjection

pytestmark = [pytest.mark.slow_runtime]


@pytest.mark.parametrize(
    "reason, expected",
    (
        ("settlement_inputs_pending", "settlement_inputs_pending"),
        ("settlement_market_data_unavailable", "settlement_market_data_unavailable"),
        ("settlement_evidence_conflict", "settlement_evidence_conflict"),
        ("settlement_outcomes_incomplete", "settlement_outcomes_incomplete"),
        ("private supplier payload", "settlement_unavailable"),
    ),
)
def test_settlement_retry_exposes_finite_reason_and_preserves_formal_records(reason, expected):
    class _RecoveringSettlement(Settlement):
        def settle(self, at: datetime) -> None:
            super().settle(at)
            if len(self.calls) == 1:
                raise SettlementUnavailableError(reason)

    at = datetime(2026, 8, 11, 15, 5, tzinfo=SHANGHAI)
    clock = FixedClock(at)
    settlement = _RecoveringSettlement()
    index = UnifiedFreezeIndex()
    runtime = SchedulerRuntime(
        RuntimeDependencies(
            control_pool=BoundedExecutor(
                worker_count=2,
                urgent_worker_count=1,
                queue_capacity=4,
                thread_name_prefix="test-settlement-control",
            ),
            clock=clock,
            monotonic=clock.monotonic,
            calendar=TradingCalendar(),
            cadence=CadenceFixture(at),
            market_refresh=DataRefresh(),
            freezes=Freezes(),
            reviews=SharedReviews(),
            index=index,
            observer=AsyncFreezeObserver((), capacity=4, thread_name="test-settlement-observer"),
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
        assert runtime.wait_idle(2.0)
        formal = {strategy: index.snapshot(strategy).formal for strategy in (Strategy.TOMORROW, Strategy.D25)}
        assert all(record is not None for record in formal.values())
        clock.current = at + timedelta(seconds=10)
        runtime.submit_due(clock.current)
        assert runtime.wait_idle(2.0)
        status = runtime.status()
        assert status.settlement_completed_count == 0
        assert status.recent_errors[-1].code == f"settlement:{expected}"
        assert "private supplier payload" not in repr(status)
        clock.current = at + timedelta(seconds=20)
        runtime.submit_due(clock.current)
        assert runtime.wait_idle(2.0)
        assert runtime.status().settlement_completed_count == 1
        assert {strategy: index.snapshot(strategy).formal for strategy in formal} == formal
        assert len(settlement.calls) == 2
    finally:
        assert runtime.stop(ShutdownDeadline.start(2.0)).completed


def test_settlement_recovery_matches_system_and_strategy_independently():
    from trader.recommendation.application.runtime.runtime_issues import RuntimeIssueIndex

    issues = RuntimeIssueIndex()
    at = datetime.fromisoformat("2026-11-27T16:00:00+08:00")
    for strategy in (None, Strategy.D25, Strategy.TOMORROW):
        issues.record("settlement_failed", "settlement", strategy, at)
    for scope in (None, Strategy.TOMORROW):
        issues.resolve(at, stages=frozenset({"settlement"}), strategy=scope)
    result = issues.snapshot()
    assert dict(result.strategy_error_codes) == {"d25": "settlement_failed"}
    assert [i.strategy for i in result.recent_errors if i.recovery_status == "active"] == [Strategy.D25]
    issues.resolve(at, stages=frozenset({"settlement"}), strategy=Strategy.D25)
    assert issues.snapshot().last_error_code == ""
    assert all(i.recovery_status == "recovered" for i in issues.snapshot().recent_errors)


@pytest.mark.parametrize("hour,minute,second", ((15, 0, 0), (15, 0, 1), (15, 5, 0), (19, 30, 0)))
def test_after_close_cold_start_recovers_missing_scored_strategies_and_long(hour, minute, second) -> None:
    after_close = datetime(2026, 8, 11, hour, minute, second, tzinfo=SHANGHAI)
    market_refresh = DataRefresh()
    freezes = Freezes()
    reviews = SharedReviews()
    settlement = Settlement()
    index = UnifiedFreezeIndex()
    sealing = Sealing(index)
    clock = FixedClock(after_close)
    runtime = SchedulerRuntime(
        RuntimeDependencies(
            control_pool=BoundedExecutor(
                worker_count=2,
                urgent_worker_count=1,
                queue_capacity=4,
                thread_name_prefix="test-control",
            ),
            clock=clock,
            monotonic=clock.monotonic,
            calendar=TradingCalendar(),
            cadence=CadenceFixture(after_close),
            market_refresh=market_refresh,
            freezes=freezes,
            reviews=reviews,
            index=index,
            observer=AsyncFreezeObserver((), capacity=4, thread_name="test-after-close-observer"),
            sealing=sealing,
            settlement=settlement,
            research_factory=NoopResearchRuntime,
            publish_freeze=lambda _event: None,
        ),
        config_version="runtime-current",
        shutdown_timeout_seconds=2.0,
    )

    runtime.start()
    try:
        runtime.submit_due(after_close)
        assert runtime.wait_idle(2.0)
        formal = {strategy: index.snapshot(strategy).formal for strategy in (Strategy.TOMORROW, Strategy.D25)}
        assert all(record is not None and record.commit_kind == "close_fallback" for record in formal.values())
        clock.current = after_close + timedelta(seconds=10)
        runtime.submit_due(clock.current)
        assert runtime.wait_idle(2.0)
        assert {strategy: index.snapshot(strategy).formal for strategy in formal} == formal
        assert index.snapshot(Strategy.LONG).formal is None
    finally:
        runtime.stop(ShutdownDeadline.start(2.0))

    assert set(market_refresh.calls) == {Strategy.TOMORROW, Strategy.D25, Strategy.LONG}
    assert reviews.calls == []
    assert {(strategy, recovery_path) for strategy, recovery_path, _version in sealing.close_fallback_calls} == {
        (Strategy.TOMORROW, "close_rebuild"),
        (Strategy.D25, "close_rebuild"),
    }
    assert all(version.startswith("official-close:") for _strategy, _path, version in sealing.close_fallback_calls)
    assert all(index.snapshot(strategy).current is not None for strategy in (Strategy.TOMORROW, Strategy.D25))
    assert index.snapshot(Strategy.LONG).current is not None
    assert settlement.calls == [after_close + timedelta(seconds=10)]
    assert sum(request.task is PipelineTask.CLOSE_QUOTES for request in market_refresh.task_requests) == 1
    assert sealing.calls == []


@pytest.mark.parametrize("loading_history", (False, True))
@pytest.mark.parametrize("hour,minute,second", ((15, 0, 0), (15, 0, 1), (15, 5, 0), (19, 30, 0)))
def test_after_close_source_failure_retries_before_publishing_formal_records(
    tmp_path: Path,
    loading_history: bool,
    hour: int,
    minute: int,
    second: int,
) -> None:
    after_close = datetime(2026, 8, 11, hour, minute, second, tzinfo=SHANGHAI)
    history = PublishedHistoryCache(
        ReadPublishedHistoryUseCase(SQLitePublishedHistorySnapshot(tmp_path / "history", sqlite_policy=SQLitePolicyFixture())),
        lookback_sessions=61,
        monotonic=time.monotonic,
        projection_owner=SharedHistoryProjection(ReadPublishedHistoryUseCase(SQLitePublishedHistorySnapshot(tmp_path / "history", sqlite_policy=SQLitePolicyFixture())), monotonic=time.monotonic, settings=HistoryPreloadSettings(warn_after_seconds=300.0)),
    )
    history.record_maintenance("loading", stage="reading_published_snapshot")

    class FailingOnceCloseData(DataRefresh):
        def refresh_task(self, request) -> RefreshOutcome:
            outcome = super().refresh_task(request)
            if request.task is PipelineTask.CLOSE_QUOTES:
                attempts = sum(item.task is PipelineTask.CLOSE_QUOTES for item in self.task_requests)
                if attempts == 1:
                    if loading_history:
                        try:
                            history.load(("600001",))
                        except MarketDataPendingError as exc:
                            raise DataRefreshPendingError(FailureCode(exc)) from exc
                    raise DataRefreshUnavailableError("controlled_close_source_failure")
            return outcome

    market_refresh = FailingOnceCloseData()
    reviews = SharedReviews()
    settlement = Settlement()
    index = UnifiedFreezeIndex()
    sealing = Sealing(index)
    clock = FixedClock(after_close)
    runtime = SchedulerRuntime(
        RuntimeDependencies(
            control_pool=BoundedExecutor(
                worker_count=2,
                urgent_worker_count=1,
                queue_capacity=4,
                thread_name_prefix="test-control",
            ),
            clock=clock,
            monotonic=clock.monotonic,
            calendar=TradingCalendar(),
            cadence=CadenceFixture(after_close),
            market_refresh=market_refresh,
            freezes=Freezes(),
            reviews=reviews,
            index=index,
            observer=AsyncFreezeObserver((), capacity=4, thread_name="test-close-retry-observer"),
            sealing=sealing,
            settlement=settlement,
            research_factory=NoopResearchRuntime,
            publish_freeze=lambda _event: None,
        ),
        config_version="runtime-current",
        shutdown_timeout_seconds=2.0,
    )
    close_key = SchedulePointKey(after_close.date().isoformat(), SchedulePoint.CLOSE_QUOTES, "-")

    runtime.start()
    try:
        runtime._record_failure("refresh", "market_feature_calculation_cancelled", task=PipelineTask.FULL_MARKET)
        runtime.submit_due(after_close)
        assert runtime.wait_idle(2.0)
        failed = runtime.status()
        assert failed.refresh_failure_count == (1 if loading_history else 2)
        assert all(issue.recovery_status == "active" for issue in failed.recent_errors)
        assert failed.cadence.schedule_points[close_key].status is SchedulePointStatus.RETRY_WAIT
        assert all(index.snapshot(strategy).formal is None for strategy in (Strategy.TOMORROW, Strategy.D25))
        assert index.snapshot(Strategy.LONG).current is not None
        assert sealing.close_fallback_calls == []
        assert settlement.calls == []

        clock.current = after_close + timedelta(milliseconds=999)
        runtime.submit_due(clock.current)
        assert runtime.wait_idle(2.0)
        assert sum(item.task is PipelineTask.CLOSE_QUOTES for item in market_refresh.task_requests) == 1
        clock.current = after_close + timedelta(seconds=1)
        runtime.submit_due(clock.current)
        assert runtime.wait_idle(2.0)
        recovered = runtime.status()
        assert recovered.last_error_code == ""
        assert len(recovered.recent_errors) == failed.refresh_failure_count
        assert all(issue.resolved_at == clock.current for issue in recovered.recent_errors)
        formal = {strategy: index.snapshot(strategy).formal for strategy in (Strategy.TOMORROW, Strategy.D25)}
        assert all(record is not None and record.commit_kind == "close_fallback" for record in formal.values())
        assert runtime.status().cadence.schedule_points[close_key].status is SchedulePointStatus.RETRY_WAIT
        clock.current = after_close + timedelta(seconds=10)
        runtime.submit_due(clock.current)
        assert runtime.wait_idle(2.0)
        assert {strategy: index.snapshot(strategy).formal for strategy in formal} == formal
        assert runtime.status().cadence.schedule_points[close_key].status is SchedulePointStatus.COMPLETED
    finally:
        runtime.stop(ShutdownDeadline.start(2.0))

    assert sum(item.task is PipelineTask.CLOSE_QUOTES for item in market_refresh.task_requests) == 2
    assert len(sealing.close_fallback_calls) == 2
    assert sealing.calls == []
    assert reviews.calls == []
    assert index.snapshot(Strategy.LONG).formal is None
    assert settlement.calls == [after_close + timedelta(seconds=10)]


@pytest.mark.parametrize(
    ("retained_head", "retained_shadow"),
    ((None, False), (Strategy.TOMORROW, False), (Strategy.D25, False), (Strategy.TOMORROW, True)),
)
def test_after_close_current_reuse_requires_a_non_retained_head(retained_head, retained_shadow) -> None:
    before_close = datetime(2026, 8, 11, 14, 49, 55, tzinfo=SHANGHAI)
    after_close = datetime(2026, 8, 11, 15, 5, tzinfo=SHANGHAI)
    market_refresh = DataRefresh()
    index = UnifiedFreezeIndex()
    sealing = Sealing(index)
    runtime = SchedulerRuntime(
        RuntimeDependencies(
            control_pool=BoundedExecutor(
                worker_count=2,
                urgent_worker_count=1,
                queue_capacity=4,
                thread_name_prefix="test-control",
            ),
            clock=FixedClock(after_close),
            calendar=TradingCalendar(),
            cadence=CadenceFixture(after_close),
            market_refresh=market_refresh,
            freezes=Freezes(),
            reviews=SharedReviews(),
            index=index,
            observer=AsyncFreezeObserver((), capacity=4, thread_name="test-after-close-current-observer"),
            sealing=sealing,
            settlement=Settlement(),
            research_factory=NoopResearchRuntime,
            publish_freeze=lambda _event: None,
        ),
        config_version="runtime-current",
        shutdown_timeout_seconds=2.0,
    )
    for strategy in (Strategy.TOMORROW, Strategy.D25):
        current = replace(
            BuildScoredFreeze(strategy, sequence=1),
            trade_date=before_close.date(),
            observed_at=before_close,
        )
        if retained_shadow and strategy is retained_head:
            versions = (*current.input_versions, ("execution_mode", "shadow"), ("production_authority", "false"))
            current = replace(current, items=(), input_versions=versions)
        assert index.publish(current, expected_version=None).accepted
    if retained_head is not None:
        gap = ScoredHeadGap(retained_head, before_close.date(), before_close, "model_input_pending")
        prepared = UnifiedProfilePair("default", index, (), (), (), head_gaps=(gap,))
        assert UnifiedFreezeIndex.publish_scored_batch((prepared,)).accepted

    runtime.start()
    runtime.submit_due(after_close)
    assert runtime.wait_idle(2.0)
    runtime.stop(ShutdownDeadline.start(2.0))

    expected_requests = {Strategy.LONG} if retained_head is None else {Strategy.LONG, retained_head}
    assert {request.strategy for request in market_refresh.requests if request.phase != "quote_overlay"} == expected_requests
    assert {(strategy, recovery_path) for strategy, recovery_path, _version in sealing.close_fallback_calls} == {
        (strategy, "close_rebuild" if strategy is retained_head else "current")
        for strategy in (Strategy.TOMORROW, Strategy.D25)
    }
    assert all(
        index.snapshot(strategy).formal.commit_kind == "close_fallback"
        for strategy in (Strategy.TOMORROW, Strategy.D25)
    )
    assert index.snapshot(Strategy.LONG).formal is None


def test_before_close_catches_up_once_per_publication_and_retries_incomplete_scans():
    start = datetime(2026, 8, 11, 7, 0, tzinfo=SHANGHAI)
    clock = FixedClock(start)
    publication = None
    tomorrow, d25 = [], []
    benchmark = Settlement()

    def settle_d25(at):
        d25.append(at)
        if len(d25) == 1:
            raise RuntimeError("temporary failure")

    runtime = SchedulerRuntime(
        RuntimeDependencies(
            control_pool=BoundedExecutor(worker_count=1, queue_capacity=4, thread_name_prefix="test-catch-up"),
            clock=clock, calendar=TradingCalendar(), cadence=CadenceFixture(start),
            market_refresh=DataRefresh(), freezes=Freezes(), reviews=SharedReviews(), index=UnifiedFreezeIndex(),
            observer=AsyncFreezeObserver((), capacity=4, thread_name="test-catch-up-observer"),
            sealing=Sealing(), settlement=benchmark, research_factory=NoopResearchRuntime,
            publish_freeze=lambda _event: None, monotonic=clock.monotonic,
            tomorrow_settlement=tomorrow.append, d25_settlement=settle_d25,
            settlement_publication=lambda: publication,
            settlement_scan_at_start=lambda strategy: strategy is Strategy.D25 or len(tomorrow) % 2 == 0,
        ),
        config_version="runtime-current",
        shutdown_timeout_seconds=2.0,
    )

    def tick(seconds):
        clock.current = start + timedelta(seconds=seconds)
        runtime.submit_due(clock.current)
        assert runtime.wait_idle(2.0)
        return len(tomorrow), len(d25)

    runtime.start()
    try:
        assert tick(0) == (0, 0)
        publication = "first"
        assert tick(1) == (1, 1)
        assert tick(59) == (1, 1)
        assert tick(61) == (2, 2)
        assert tick(121) == (2, 2)
        publication = "second"
        assert tick(181) == (3, 3)
        publication = "third"
        assert tick(241) == (4, 4)
        assert tick(301) == (5, 4)
        assert tick(361) == (6, 4)
        assert tick(421) == (6, 4)
        assert not benchmark.calls
        publication = "fourth"
        assert tick(8 * 3600 - 1) == (7, 5)
        assert tick(8 * 3600) == (8, 6)
    finally:
        runtime.stop(ShutdownDeadline.start(2.0))


@pytest.mark.parametrize("missing_head", (None, Strategy.TOMORROW, Strategy.D25))
def test_after_close_target_settlement_does_not_wait_for_new_formal_records(missing_head) -> None:
    after_close = datetime(2026, 8, 11, 15, 5, tzinfo=SHANGHAI)

    class PendingCloseInput(DataRefresh):
        def refresh_task(self, request):
            if missing_head is not None and request.task is PipelineTask.CLOSE_QUOTES:
                self.task_requests.append(request)
                raise DataRefreshPendingError("close_input_pending")
            return super().refresh_task(request)

    market_refresh = PendingCloseInput()
    index = UnifiedFreezeIndex()
    settlement = Settlement()
    tomorrow_settlements: list[datetime] = []
    d25_settlements: list[datetime] = []
    elapsed = 0.0

    def settle_d25(at):
        d25_settlements.append(at)
        if missing_head is None and len(d25_settlements) == 1:
            raise RuntimeError("temporary settlement failure")

    for strategy in (Strategy.TOMORROW, Strategy.D25):
        if strategy is missing_head:
            continue
        formal = replace(BuildScoredFreeze(strategy, sequence=1), trade_date=after_close.date())
        assert index.restore_formal(CommittedFreezeRecord(formal, after_close, "scheduled"))
    existing = {strategy: index.snapshot(strategy).formal for strategy in (Strategy.TOMORROW, Strategy.D25)}
    runtime = SchedulerRuntime(
        RuntimeDependencies(
            control_pool=BoundedExecutor(
                worker_count=2,
                urgent_worker_count=1,
                queue_capacity=4,
                thread_name_prefix="test-control",
            ),
            clock=FixedClock(after_close),
            calendar=TradingCalendar(),
            cadence=CadenceFixture(after_close),
            market_refresh=market_refresh,
            freezes=Freezes(),
            reviews=SharedReviews(),
            index=index,
            observer=AsyncFreezeObserver((), capacity=4, thread_name="test-after-close-formal-observer"),
            sealing=Sealing(),
            settlement=settlement,
            tomorrow_settlement=tomorrow_settlements.append,
            d25_settlement=settle_d25,
            monotonic=lambda: elapsed,
            research_factory=NoopResearchRuntime,
            publish_freeze=lambda _event: None,
        ),
        config_version="runtime-current",
        shutdown_timeout_seconds=2.0,
    )

    runtime.start()
    runtime.submit_due(after_close)
    assert runtime.wait_idle(2.0)
    if missing_head is None:
        code = "settlement:d25_settlement:RuntimeError"
        assert dict(runtime.status().strategy_error_codes)["d25"] == code
        assert next(i for i in runtime.status().recent_errors if i.code == code).recovery_status == "active"
        elapsed = 61.0
        runtime.submit_due(after_close + timedelta(seconds=61))
        assert runtime.wait_idle(2.0)
        assert "d25" not in dict(runtime.status().strategy_error_codes)
        assert next(i for i in runtime.status().recent_errors if i.code == code).recovery_status == "recovered"
    runtime.stop(ShutdownDeadline.start(2.0))

    assert (PipelineTask.CLOSE_QUOTES in {request.task for request in market_refresh.task_requests}) is (missing_head is not None)
    assert not [request for request in market_refresh.task_requests if request.task is PipelineTask.TOPK_QUOTES]
    expected = [after_close, after_close + timedelta(seconds=61)] if missing_head is None else [after_close]
    assert tomorrow_settlements == d25_settlements == expected
    assert settlement.calls == ([after_close] if missing_head is None else [])
    assert {strategy: index.snapshot(strategy).formal for strategy in existing} == existing
    assert index.snapshot(Strategy.LONG).current is not None
    assert index.snapshot(Strategy.LONG).formal is None
