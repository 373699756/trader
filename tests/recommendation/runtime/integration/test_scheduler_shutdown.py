from __future__ import annotations

import threading
from dataclasses import replace
from datetime import datetime, timedelta

import pytest

from tests.helpers.recommendation.publication.freeze_identity import NOW
from tests.helpers.recommendation.runtime.scheduler import (
    CadenceFixture,
    DataRefresh,
    FixedClock,
    Freezes,
    NoopResearchRuntime,
    RoundCleanupRuntime,
    Sealing,
    Settlement,
    SharedReviews,
    TradingCalendar,
)
from trader.infra.shutdown import ShutdownDeadline
from trader.infra.workers import BoundedExecutor
from trader.recommendation.application.pipeline.freeze_publish.freeze_observers import AsyncFreezeObserver
from trader.recommendation.application.pipeline.freeze_publish.snapshot_publisher import UnifiedFreezeIndex
from trader.recommendation.application.runtime.cadence import PipelineTask, ScheduledPipelineTask
from trader.recommendation.application.runtime.runtime_dependencies import RuntimeDependencies
from trader.recommendation.application.runtime.schedule import MarketPhase, SHANGHAI
from trader.recommendation.application.runtime.scheduler_runtime import SchedulerRuntime
from trader.recommendation.domain.publication.models import Strategy

pytestmark = [pytest.mark.slow_runtime]


def test_stopping_queued_wave_releases_round_without_releasing_running_work() -> None:
    runtime = RoundCleanupRuntime()
    entered = threading.Event()
    release = threading.Event()

    def block(_item: ScheduledPipelineTask) -> None:
        entered.set()
        release.wait()

    runtime._score_lane._processor = block
    scheduled = ScheduledPipelineTask(PipelineTask.SCORE, NOW, MarketPhase.BEFORE_CLOSE)
    runtime._score_lane.start()
    try:
        runtime._score_lane.offer(scheduled)
        assert entered.wait(1.0)
        queued = replace(scheduled, scheduled_at=NOW + timedelta(seconds=1))
        assert runtime._submit_round_tasks((queued,), queued)
        rounds = runtime._dependencies.rounds
        profile = runtime._dependencies.round_profile
        runtime._score_lane.close()
        assert runtime._score_lane.status().running
        following = rounds.enter(profile, (queued,))
        assert following is not None
        rounds.finish(profile, following.sequence)
    finally:
        release.set()
        assert runtime._score_lane.stop(deadline=ShutdownDeadline.start(2.0)).completed


def test_current_fixture_runs_without_the_legacy_pipeline_through_shutdown() -> None:
    morning = datetime(2026, 8, 11, 10, 0, tzinfo=SHANGHAI)
    final_window_at = datetime(2026, 8, 11, 14, 59, tzinfo=SHANGHAI)
    close_at = datetime(2026, 8, 11, 15, 0, tzinfo=SHANGHAI)
    clock = FixedClock(morning)
    market_refresh = DataRefresh()
    reviews = SharedReviews()
    settlement = Settlement()
    observed: list[str] = []
    observer = AsyncFreezeObserver(
        (lambda observation: observed.append(observation.event.event_id),),
        capacity=16,
        thread_name="test-fixture-observer",
    )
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
            clock=clock,
            monotonic=clock.monotonic,
            calendar=TradingCalendar(),
            cadence=CadenceFixture(morning),
            market_refresh=market_refresh,
            freezes=Freezes(),
            reviews=reviews,
            index=index,
            observer=observer,
            sealing=sealing,
            settlement=settlement,
            research_factory=NoopResearchRuntime,
            publish_freeze=lambda _event: None,
        ),
        config_version="runtime-current",
        shutdown_timeout_seconds=2.0,
    )

    assert runtime.start()
    try:
        runtime.submit_due()
        assert runtime.wait_idle(2.0)
        assert len(observed) == 4
        assert len(reviews.calls) == 2
        clock.current = final_window_at
        runtime.submit_due(final_window_at)
        runtime.submit_due(final_window_at)
        assert runtime.wait_idle(2.0)
        assert sealing.calls == []
        assert len(observed) == 8
        assert len(reviews.calls) == 4
        final_versions = {
            strategy: index.snapshot(strategy).current.version for strategy in (Strategy.TOMORROW, Strategy.D25)
        }
        clock.current = close_at
        runtime.submit_due(close_at)
        assert runtime.wait_idle(2.0)
        assert dict(sealing.calls) == final_versions
        assert all(
            index.snapshot(strategy).formal.commit_kind == "scheduled" for strategy in (Strategy.TOMORROW, Strategy.D25)
        )
        clock.current = close_at + timedelta(seconds=1)
        runtime.submit_due(clock.current)
        runtime.submit_due(clock.current)
        assert runtime.wait_idle(2.0)
        status = runtime.status()
    finally:
        report = runtime.stop(ShutdownDeadline.start(2.0))

    assert report.completed
    assert set(market_refresh.calls) == {Strategy.TOMORROW, Strategy.D25, Strategy.LONG}
    assert set(reviews.calls) == {Strategy.TOMORROW, Strategy.D25}
    assert len(observed) == 8
    assert {strategy for strategy, version in sealing.calls if version} == {Strategy.TOMORROW, Strategy.D25}
    assert sealing.close_fallback_calls == []
    assert settlement.calls == [close_at + timedelta(seconds=1)]
    assert status.freeze_completed_count == 2
    assert status.settlement_completed_count == 1
    assert status.phase is MarketPhase.AFTER_CLOSE
    assert status.config_version == "runtime-current"
    assert all(index.snapshot(strategy).current is not None for strategy in Strategy)
    assert not any(thread.name.startswith("trader-") for thread in threading.enumerate())
    assert runtime.submit_due(close_at) == 30.0
    assert runtime.status().control_rejected_count == status.control_rejected_count
