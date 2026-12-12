from __future__ import annotations

import threading
from dataclasses import replace
from datetime import date, datetime, timedelta

import pytest

from tests.helpers.recommendation.runtime.scheduler import (
    BlockingScoringInputs,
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
from trader.infra.shutdown import ShutdownDeadline
from trader.infra.workers import BoundedExecutor
from trader.recommendation.application.pipeline.freeze_publish.freeze_observers import AsyncFreezeObserver
from trader.recommendation.application.pipeline.freeze_publish.snapshot_publisher import UnifiedFreezeIndex
from trader.recommendation.application.ports.runtime import (
    CycleRequest,
    DataRefreshUnavailableError,
    FreezeUnavailableError,
    RefreshOutcome,
)
from trader.recommendation.application.runtime.cadence import PipelineTask, ScheduledPipelineTask
from trader.recommendation.application.runtime.runtime_dependencies import RuntimeDependencies
from trader.recommendation.application.runtime.schedule import MarketPhase, SHANGHAI
from trader.recommendation.application.runtime.scheduler_runtime import SchedulerRuntime
from trader.recommendation.domain.publication.freeze_identity import ScoredFreeze
from trader.recommendation.domain.publication.models import Strategy

pytestmark = [pytest.mark.slow_runtime]


@pytest.mark.parametrize("block_full_market", (False, True))
def test_periodic_tick_does_not_score_until_a_scoring_input_finishes(block_full_market: bool) -> None:
    observed_at = datetime(2026, 8, 11, 10, 0, tzinfo=SHANGHAI)
    market_refresh = BlockingScoringInputs(block_full_market=block_full_market)
    index = UnifiedFreezeIndex()

    class TrackingFreezes(Freezes):
        def __init__(self) -> None:
            self.build_started = threading.Event()

        def build_local(self, request: CycleRequest):
            if request.strategy is not Strategy.LONG:
                self.build_started.set()
            return super().build_local(request)

    freezes = TrackingFreezes()
    runtime = SchedulerRuntime(
        RuntimeDependencies(
            control_pool=BoundedExecutor(
                worker_count=2,
                urgent_worker_count=1,
                queue_capacity=4,
                thread_name_prefix="test-control",
            ),
            clock=FixedClock(observed_at),
            calendar=TradingCalendar(),
            cadence=CadenceFixture(observed_at),
            market_refresh=market_refresh,
            freezes=freezes,
            reviews=SharedReviews(),
            index=index,
            observer=AsyncFreezeObserver((), capacity=4, thread_name="test-input-trigger-observer"),
            sealing=Sealing(),
            settlement=Settlement(),
            research_factory=NoopResearchRuntime,
            publish_freeze=lambda _event: None,
        ),
        config_version="runtime-current",
        shutdown_timeout_seconds=2.0,
    )

    runtime.start()
    try:
        runtime.submit_due(observed_at)
        if block_full_market:
            assert market_refresh.full_market_started.wait(1.0)
            assert not market_refresh.candidate_started.is_set()
            market_refresh.release_full_market.set()
        assert market_refresh.candidate_started.wait(1.0)
        runtime.submit_due(observed_at + timedelta(seconds=2))
        candidate_lane = next(
            lane for lane in runtime.status().task_lanes if lane.name == "trader-task-score-wave"
        )
        assert candidate_lane.running
        assert not candidate_lane.pending
        assert not freezes.build_started.wait(0.2)
        assert index.snapshot(Strategy.TOMORROW).current is None

        market_refresh.release_candidate.set()
        assert runtime.wait_idle(2.0)
    finally:
        market_refresh.release_full_market.set()
        market_refresh.release_candidate.set()
        runtime.stop(ShutdownDeadline.start(2.0))

    assert isinstance(index.snapshot(Strategy.TOMORROW).current, ScoredFreeze)
    assert isinstance(index.snapshot(Strategy.D25).current, ScoredFreeze)


@pytest.mark.parametrize("task", (PipelineTask.CANDIDATE_QUOTES, PipelineTask.INTRADAY_TAIL))
@pytest.mark.parametrize("changed", (False, True))
def test_scoring_input_refresh_triggers_score_only_when_changed(task, changed) -> None:
    observed_at = datetime(2026, 8, 11, 14, 0, tzinfo=SHANGHAI)

    class UnchangedCandidates(DataRefresh):
        def refresh_task(self, request) -> RefreshOutcome:
            outcome = super().refresh_task(request)
            if request.task is task:
                return replace(outcome, changed=changed, data_version="input:stable")
            return outcome

    market_refresh = UnchangedCandidates()
    freezes = Freezes()
    runtime = SchedulerRuntime(
        RuntimeDependencies(
            control_pool=BoundedExecutor(
                worker_count=2,
                urgent_worker_count=1,
                queue_capacity=4,
                thread_name_prefix="test-control",
            ),
            clock=FixedClock(observed_at),
            calendar=TradingCalendar(),
            cadence=CadenceFixture(observed_at),
            market_refresh=market_refresh,
            freezes=freezes,
            reviews=SharedReviews(),
            index=UnifiedFreezeIndex(),
            observer=AsyncFreezeObserver((), capacity=4, thread_name="test-unchanged-input-observer"),
            sealing=Sealing(),
            settlement=Settlement(),
            research_factory=NoopResearchRuntime,
            publish_freeze=lambda _event: None,
        ),
        config_version="runtime-current",
        shutdown_timeout_seconds=2.0,
    )

    runtime.start()
    runtime._dispatch_pipeline_task(
        ScheduledPipelineTask(task, observed_at, MarketPhase.BEFORE_CLOSE)
    )
    assert runtime.wait_idle(2.0)
    runtime.stop(ShutdownDeadline.start(2.0))

    assert freezes.input_quality_status() == ()
    assert market_refresh.calls == ([Strategy.TOMORROW, Strategy.D25] if changed else [])


def test_midday_continues_ten_second_scoring_and_review() -> None:
    midday = datetime(2026, 8, 11, 12, 15, tzinfo=SHANGHAI)
    clock = FixedClock(midday)
    market_refresh = DataRefresh()
    reviews = SharedReviews()
    index = UnifiedFreezeIndex()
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
            cadence=CadenceFixture(midday),
            market_refresh=market_refresh,
            freezes=Freezes(),
            reviews=reviews,
            index=index,
            observer=AsyncFreezeObserver((), capacity=4, thread_name="test-midday-observer"),
            sealing=Sealing(),
            settlement=Settlement(),
            research_factory=NoopResearchRuntime,
            publish_freeze=lambda _event: None,
        ),
        config_version="runtime-current",
        shutdown_timeout_seconds=2.0,
    )

    runtime.start()
    runtime.submit_due(midday)
    assert runtime.wait_idle(2.0)
    clock.current = midday + timedelta(seconds=10)
    runtime.submit_due(clock.current)
    assert runtime.wait_idle(2.0)
    runtime.stop(ShutdownDeadline.start(2.0))

    scoring_calls = [request.strategy for request in market_refresh.requests if request.phase != "quote_overlay"]
    assert {
        strategy: scoring_calls.count(strategy) for strategy in (Strategy.TOMORROW, Strategy.D25, Strategy.LONG)
    } == {
        Strategy.TOMORROW: 2,
        Strategy.D25: 2,
        Strategy.LONG: 2,
    }
    assert {request.phase for request in market_refresh.requests} <= {"before_close", "quote_overlay"}
    assert all(request.allow_review for request in market_refresh.requests if request.strategy is not Strategy.LONG)
    assert set(reviews.calls) == {Strategy.TOMORROW, Strategy.D25}
    assert all(index.snapshot(strategy).current is not None for strategy in Strategy)


def test_midday_pending_draft_does_not_disable_later_scoring() -> None:
    midday = datetime(2026, 8, 11, 12, 15, tzinfo=SHANGHAI)
    clock = FixedClock(midday)

    class DraftOnlyFreezes(Freezes):
        def __init__(self) -> None:
            self.drafts: set[tuple[Strategy, date]] = set()

        def has_local_draft(self, strategy: Strategy, trade_date: date) -> bool:
            return (strategy, trade_date) in self.drafts

        def build_local(self, request: CycleRequest):
            if request.strategy is Strategy.TOMORROW:
                self.drafts.add((request.strategy, request.trade_date))
                raise FreezeUnavailableError("security_master_coverage_incomplete")
            return super().build_local(request)

    market_refresh = DataRefresh()
    freezes = DraftOnlyFreezes()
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
            cadence=CadenceFixture(midday),
            market_refresh=market_refresh,
            freezes=freezes,
            reviews=SharedReviews(),
            index=UnifiedFreezeIndex(),
            observer=AsyncFreezeObserver((), capacity=4, thread_name="test-midday-draft-observer"),
            sealing=Sealing(),
            settlement=Settlement(),
            research_factory=NoopResearchRuntime,
            publish_freeze=lambda _event: None,
        ),
        config_version="runtime-current",
        shutdown_timeout_seconds=2.0,
    )

    runtime.start()
    runtime.submit_due(midday)
    assert runtime.wait_idle(2.0)
    clock.current = midday + timedelta(seconds=10)
    runtime.submit_due(clock.current)
    assert runtime.wait_idle(2.0)
    runtime.stop(ShutdownDeadline.start(2.0))

    assert market_refresh.calls.count(Strategy.TOMORROW) == 2
    assert freezes.has_local_draft(Strategy.TOMORROW, midday.date())


def test_midday_continuous_loop_retries_failed_input() -> None:
    midday = datetime(2026, 8, 11, 12, 15, tzinfo=SHANGHAI)
    clock = FixedClock(midday)

    class FailingOnceData(DataRefresh):
        def __init__(self) -> None:
            super().__init__()
            self.failed = False

        def refresh(self, request: CycleRequest) -> None:
            super().refresh(request)
            if request.strategy is Strategy.TOMORROW and not self.failed:
                self.failed = True
                raise DataRefreshUnavailableError("source_unavailable")

    market_refresh = FailingOnceData()
    index = UnifiedFreezeIndex()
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
            cadence=CadenceFixture(midday),
            market_refresh=market_refresh,
            freezes=Freezes(),
            reviews=SharedReviews(),
            index=index,
            observer=AsyncFreezeObserver((), capacity=4, thread_name="test-midday-retry-observer"),
            sealing=Sealing(),
            settlement=Settlement(),
            research_factory=NoopResearchRuntime,
            publish_freeze=lambda _event: None,
        ),
        config_version="runtime-current",
        shutdown_timeout_seconds=2.0,
    )

    runtime.start()
    runtime.submit_due(midday)
    assert runtime.wait_idle(2.0)
    clock.current = midday + timedelta(seconds=10)
    runtime.submit_due(clock.current)
    assert runtime.wait_idle(2.0)
    runtime.stop(ShutdownDeadline.start(2.0))

    scoring_calls = [request.strategy for request in market_refresh.requests if request.phase != "quote_overlay"]
    assert scoring_calls.count(Strategy.TOMORROW) == 2
    assert scoring_calls.count(Strategy.D25) == 1
    assert scoring_calls.count(Strategy.LONG) == 2
    assert index.snapshot(Strategy.TOMORROW).current is not None


def test_midday_recovery_does_not_queue_duplicate_while_lane_is_running() -> None:
    midday = datetime(2026, 8, 11, 12, 15, tzinfo=SHANGHAI)
    clock = FixedClock(midday)
    entered = threading.Event()
    release = threading.Event()

    class BlockingData(DataRefresh):
        def refresh(self, request: CycleRequest) -> None:
            super().refresh(request)
            if request.strategy is Strategy.TOMORROW:
                entered.set()
                release.wait(timeout=1.0)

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
            cadence=CadenceFixture(midday),
            market_refresh=BlockingData(),
            freezes=Freezes(),
            reviews=SharedReviews(),
            index=UnifiedFreezeIndex(),
            observer=AsyncFreezeObserver((), capacity=4, thread_name="test-midday-active-observer"),
            sealing=Sealing(),
            settlement=Settlement(),
            research_factory=NoopResearchRuntime,
            publish_freeze=lambda _event: None,
        ),
        config_version="runtime-current",
        shutdown_timeout_seconds=2.0,
    )

    runtime.start()
    runtime.submit_due(midday)
    assert entered.wait(timeout=1.0)
    clock.current = midday + timedelta(seconds=10)
    runtime.submit_due(clock.current)
    score_lane = runtime._score_lane.status()
    release.set()
    assert runtime.wait_idle(2.0)
    runtime.stop(ShutdownDeadline.start(2.0))

    assert score_lane.running
    assert score_lane.offered_count == 1
    assert score_lane.pending is False


def test_afternoon_schedule_keeps_tomorrow_d25_and_long_running() -> None:
    afternoon = datetime(2026, 8, 11, 13, 30, tzinfo=SHANGHAI)
    market_refresh = DataRefresh()
    runtime = SchedulerRuntime(
        RuntimeDependencies(
            control_pool=BoundedExecutor(
                worker_count=2,
                urgent_worker_count=1,
                queue_capacity=4,
                thread_name_prefix="test-control",
            ),
            clock=FixedClock(afternoon),
            calendar=TradingCalendar(),
            cadence=CadenceFixture(afternoon),
            market_refresh=market_refresh,
            freezes=Freezes(),
            reviews=SharedReviews(),
            index=UnifiedFreezeIndex(),
            observer=AsyncFreezeObserver((), capacity=1, thread_name="test-afternoon-observer"),
            sealing=Sealing(),
            settlement=Settlement(),
            research_factory=NoopResearchRuntime,
            publish_freeze=lambda _event: None,
        ),
        config_version="runtime-current",
        shutdown_timeout_seconds=2.0,
    )

    runtime.start()
    runtime.submit_due(afternoon)
    assert runtime.wait_idle(1.0)
    status = runtime.status()
    runtime.stop(ShutdownDeadline.start(1.0))

    assert set(market_refresh.calls) == {Strategy.TOMORROW, Strategy.D25, Strategy.LONG}
    assert status.publish_rejection_count == 0
    assert status.strategy_error_codes == ()
