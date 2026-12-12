from __future__ import annotations

import threading
from dataclasses import replace
from datetime import datetime, timedelta

import pytest

from tests.helpers.recommendation.publication.freeze_identity import NOW, BuildScoredFreeze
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
    WaitForCondition,
)
from trader.infra.shutdown import ShutdownDeadline
from trader.infra.workers import BoundedExecutor
from trader.recommendation.application.pipeline.freeze_publish.freeze_observers import AsyncFreezeObserver
from trader.recommendation.application.pipeline.freeze_publish.snapshot_publisher import UnifiedFreezeIndex
from trader.recommendation.application.ports.runtime import CycleRequest, FreezeUnavailableError
from trader.recommendation.application.runtime.cadence import PipelineTask, ScheduledPipelineTask
from trader.recommendation.application.runtime.runtime_dependencies import RuntimeDependencies
from trader.recommendation.application.runtime.schedule import MarketPhase, SHANGHAI, SchedulePoint
from trader.recommendation.application.runtime.scheduler_runtime import SchedulerRuntime
from trader.recommendation.domain.publication.freeze_identity import CommittedFreezeRecord, ScoredFreeze
from trader.recommendation.domain.publication.models import RecommendationAction, Strategy

pytestmark = [pytest.mark.slow_runtime]


def test_scheduler_refreshes_frozen_tomorrow_overlay_without_mutating_formal_freeze() -> None:
    observed_at = datetime(2026, 8, 11, 15, 5, tzinfo=SHANGHAI)
    frozen_at = observed_at.replace(hour=14, minute=50)
    index = UnifiedFreezeIndex()
    source = BuildScoredFreeze(Strategy.TOMORROW, sequence=1)
    source_quote = source.items[0].quote
    assert source_quote is not None
    source = replace(
        source,
        trade_date=observed_at.date(),
        observed_at=frozen_at - timedelta(seconds=1),
        items=(
            replace(
                source.items[0],
                quote=replace(source_quote, source_time=frozen_at - timedelta(seconds=1)),
            ),
        ),
    )
    record = CommittedFreezeRecord(source, frozen_at, "scheduled")
    assert index.restore_formal(record)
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
            market_refresh=DataRefresh(),
            freezes=Freezes(),
            reviews=SharedReviews(),
            index=index,
            observer=AsyncFreezeObserver((), capacity=4, thread_name="test-frozen-overlay-observer"),
            sealing=Sealing(),
            settlement=Settlement(),
            research_factory=NoopResearchRuntime,
            publish_freeze=lambda _event: None,
        ),
        config_version="runtime-current",
        shutdown_timeout_seconds=2.0,
    )
    request = CycleRequest(
        Strategy.TOMORROW,
        observed_at.date(),
        observed_at,
        "afternoon",
        1,
        "quotes-current",
        False,
        observed_at,
    )

    runtime.start()
    runtime.submit_cycle(request)
    assert runtime.wait_idle(2.0)
    runtime.stop(ShutdownDeadline.start(2.0))

    snapshot = index.snapshot(Strategy.TOMORROW)
    assert snapshot.formal == record
    assert snapshot.current == record.freeze
    assert snapshot.overlay is None


def test_frozen_cadence_targets_formal_codes_and_refreshes_overlay_without_rescoring() -> None:
    frozen_at = datetime(2026, 8, 11, 15, 5, tzinfo=SHANGHAI)
    index = UnifiedFreezeIndex()
    source = BuildScoredFreeze(Strategy.TOMORROW, sequence=1)
    anchor = source.items[0].quote
    assert anchor is not None
    source = replace(
        source,
        trade_date=frozen_at.date(),
        observed_at=frozen_at.replace(hour=14, minute=59, second=59),
        items=(
            replace(
                source.items[0], quote=replace(anchor, source_time=frozen_at.replace(hour=14, minute=59, second=59))
            ),
        ),
    )
    visible_unselected = replace(
        source.items[0],
        code="600002",
        selected=False,
        rank=0,
        selection_rank=0,
        action=RecommendationAction.UNAVAILABLE,
        quote=replace(source.items[0].quote, code="600002"),
    )
    source = replace(source, items=(*source.items, visible_unselected))
    record = CommittedFreezeRecord(source, frozen_at.replace(hour=15, minute=0), "scheduled")
    assert index.restore_formal(record)
    d25_source = replace(
        BuildScoredFreeze(Strategy.D25, sequence=1),
        trade_date=frozen_at.date(),
        observed_at=source.observed_at,
    )
    assert index.restore_formal(CommittedFreezeRecord(d25_source, record.committed_at, "scheduled"))
    market_refresh = DataRefresh()

    class RecordingOverlayFreezes(Freezes):
        def __init__(self) -> None:
            self.overlay_times: list[datetime] = []

        def refreshed_overlay(self, current, request, previous):
            self.overlay_times.append(request.observed_at)
            return super().refreshed_overlay(current, request, previous)

    freezes = RecordingOverlayFreezes()
    runtime = SchedulerRuntime(
        RuntimeDependencies(
            control_pool=BoundedExecutor(
                worker_count=2,
                urgent_worker_count=1,
                queue_capacity=4,
                thread_name_prefix="test-control",
            ),
            clock=FixedClock(frozen_at + timedelta(seconds=2)),
            calendar=TradingCalendar(),
            cadence=CadenceFixture(frozen_at),
            market_refresh=market_refresh,
            freezes=freezes,
            reviews=SharedReviews(),
            index=index,
            observer=AsyncFreezeObserver((), capacity=4, thread_name="test-frozen-cadence-observer"),
            sealing=Sealing(),
            settlement=Settlement(),
            research_factory=NoopResearchRuntime,
            publish_freeze=lambda _event: None,
        ),
        config_version="runtime-current",
        shutdown_timeout_seconds=2.0,
    )

    runtime.start()
    runtime.submit_due(frozen_at)
    assert runtime.wait_idle(2.0)
    runtime.stop(ShutdownDeadline.start(2.0))

    assert not [request for request in market_refresh.task_requests if request.task is PipelineTask.TOPK_QUOTES]
    assert freezes.overlay_times == []
    assert not [
        request
        for request in market_refresh.requests
        if request.strategy is not Strategy.LONG and request.phase != "quote_overlay"
    ]
    snapshot = index.snapshot(Strategy.TOMORROW)
    assert snapshot.formal == record
    assert snapshot.overlay is None


def test_scheduler_does_not_run_retired_shortline_overlay_refresh() -> None:
    observed_at = datetime(2026, 8, 11, 13, 5, tzinfo=SHANGHAI)
    clock = FixedClock(observed_at)
    index = UnifiedFreezeIndex()
    source = BuildScoredFreeze(Strategy.TOMORROW, sequence=1)
    source_quote = source.items[0].quote
    assert source_quote is not None
    source = replace(
        source,
        trade_date=observed_at.date(),
        observed_at=observed_at - timedelta(minutes=1),
        items=(replace(source.items[0], quote=replace(source_quote, source_time=observed_at - timedelta(minutes=1))),),
    )
    assert index.restore_formal(CommittedFreezeRecord(source, observed_at, "scheduled"))

    class FailingOnceOverlayFreezes(Freezes):
        def __init__(self) -> None:
            self.failed = False

        def refreshed_overlay(self, current, request, previous):
            if current.strategy is Strategy.TOMORROW and not self.failed:
                self.failed = True
                raise FreezeUnavailableError("overlay_source_unavailable")
            return super().refreshed_overlay(current, request, previous)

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
            cadence=CadenceFixture(observed_at),
            market_refresh=DataRefresh(),
            freezes=Freezes(),
            reviews=SharedReviews(),
            index=index,
            observer=AsyncFreezeObserver((), capacity=4, thread_name="test-overlay-recovery-observer"),
            sealing=Sealing(),
            settlement=Settlement(),
            research_factory=NoopResearchRuntime,
            publish_freeze=lambda _event: None,
        ),
        config_version="runtime-current",
        shutdown_timeout_seconds=2.0,
    )
    first = CycleRequest(
        Strategy.TOMORROW,
        observed_at.date(),
        observed_at,
        "afternoon",
        1,
        "quotes-current",
        False,
        observed_at,
    )
    second_at = observed_at + timedelta(seconds=30)
    second = replace(first, observed_at=second_at, input_version="quotes-retry")

    runtime.start()
    runtime.submit_cycle(first)
    assert runtime.wait_idle(2.0)
    first_status = runtime.status()
    assert first_status.overlay_failure_count == 0

    clock.current = second_at
    runtime.submit_cycle(second)
    assert runtime.wait_idle(2.0)
    recovered = runtime.status()
    runtime.stop(ShutdownDeadline.start(2.0))

    assert recovered.overlay_publish_count == 0
    assert not [issue for issue in recovered.recent_errors if issue.stage == "overlay"]
    assert dict(recovered.strategy_error_codes).get("tomorrow") is None


def test_first_completed_current_can_freeze_while_newer_cycle_is_still_scoring() -> None:
    first_entered = threading.Event()
    second_entered = threading.Event()
    release_first = threading.Event()
    release_second = threading.Event()
    observed_at = datetime(2026, 8, 11, 14, 59, 30, tzinfo=SHANGHAI)
    freeze_at = observed_at.replace(hour=15, minute=0, second=0)

    class BlockingBothFreezes(Freezes):
        def build_local(self, request: CycleRequest):
            if request.sequence == 1:
                first_entered.set()
                release_first.wait(timeout=2.0)
            elif request.sequence == 2:
                second_entered.set()
                release_second.wait(timeout=2.0)
            return super().build_local(request)

    clock = FixedClock(observed_at)
    index = UnifiedFreezeIndex()
    published = []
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
            cadence=CadenceFixture(observed_at),
            market_refresh=DataRefresh(),
            freezes=BlockingBothFreezes(),
            reviews=SharedReviews(),
            index=index,
            observer=AsyncFreezeObserver((), capacity=2, thread_name="test-freeze-progress-observer"),
            sealing=Sealing(index),
            settlement=Settlement(),
            research_factory=NoopResearchRuntime,
            publish_freeze=published.append,
        ),
        config_version="runtime-current",
        shutdown_timeout_seconds=2.0,
    )
    first = CycleRequest(
        Strategy.TOMORROW,
        observed_at.date(),
        observed_at,
        "afternoon",
        1,
        "input-initial",
        False,
        observed_at,
    )
    second = replace(
        first,
        observed_at=observed_at + timedelta(seconds=10),
        sequence=2,
        input_version="input-latest",
    )
    runtime.start()
    runtime.submit_cycle(first)
    assert first_entered.wait(timeout=1.0)
    runtime.submit_cycle(second)
    release_first.set()

    try:
        assert second_entered.wait(timeout=1.0)
        current = index.snapshot(Strategy.TOMORROW).current
        assert isinstance(current, ScoredFreeze)
        assert current.sequence == 1
        clock.current = freeze_at
        runtime._dispatch_pipeline_task(  # noqa: SLF001 - verifies the score-to-freeze race boundary
            ScheduledPipelineTask(
                PipelineTask.FREEZE,
                freeze_at,
                MarketPhase.AFTER_CLOSE,
                (Strategy.TOMORROW.value,),
                SchedulePoint.AFTERNOON_FREEZE,
            )
        )
        assert WaitForCondition(lambda: index.snapshot(Strategy.TOMORROW).formal is not None)
        release_second.set()
        assert runtime.wait_idle(2.0)
    finally:
        release_first.set()
        release_second.set()
        runtime.stop(ShutdownDeadline.start(2.0))

    snapshot = index.snapshot(Strategy.TOMORROW)
    assert snapshot.formal is not None
    assert snapshot.formal.freeze.sequence == 1
    assert [event.projection.sequence for event in published if event.projection is not None] == [1]
    assert runtime.status().publish_rejection_count == 1


def test_expected_late_publish_rejection_after_freeze_is_not_a_runtime_error() -> None:
    before_freeze = datetime(2026, 8, 11, 14, 59, 59, tzinfo=SHANGHAI)
    after_freeze = datetime(2026, 8, 11, 15, 0, 1, tzinfo=SHANGHAI)
    index = UnifiedFreezeIndex()
    fixture = BuildScoredFreeze(Strategy.TOMORROW, sequence=1)
    fixture_quote = fixture.items[0].quote
    assert fixture_quote is not None
    current = replace(
        fixture,
        observed_at=before_freeze,
        items=(replace(fixture.items[0], quote=replace(fixture_quote, source_time=before_freeze)),),
    )
    assert index.publish(current, expected_version=None).accepted
    assert index.seal_for_freeze(
        Strategy.TOMORROW, boundary_at=before_freeze.replace(second=0) + timedelta(minutes=1)
    ).accepted
    runtime = SchedulerRuntime(
        RuntimeDependencies(
            control_pool=BoundedExecutor(
                worker_count=2,
                urgent_worker_count=1,
                queue_capacity=4,
                thread_name_prefix="test-control",
            ),
            clock=FixedClock(after_freeze),
            calendar=TradingCalendar(),
            cadence=CadenceFixture(after_freeze),
            market_refresh=DataRefresh(),
            freezes=Freezes(),
            reviews=SharedReviews(),
            index=index,
            observer=AsyncFreezeObserver((), capacity=1, thread_name="test-late-tomorrow-observer"),
            sealing=Sealing(),
            settlement=Settlement(),
            research_factory=NoopResearchRuntime,
            publish_freeze=lambda _event: None,
        ),
        config_version="runtime-current",
        shutdown_timeout_seconds=2.0,
    )
    request = CycleRequest(
        Strategy.TOMORROW,
        after_freeze.date(),
        after_freeze,
        "midday",
        3,
        "input-latest",
        False,
        before_freeze,
    )

    runtime.start()
    runtime.submit_cycle(request)
    assert runtime.wait_idle(1.0)
    status = runtime.status()
    runtime.stop(ShutdownDeadline.start(1.0))

    assert status.publish_rejection_count == 1
    assert status.strategy_error_codes == ()
    assert status.recent_errors == ()


def test_review_deadline_prevents_a_late_model_upgrade() -> None:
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
            clock=FixedClock(NOW),
            calendar=TradingCalendar(),
            cadence=CadenceFixture(NOW),
            market_refresh=DataRefresh(),
            freezes=Freezes(),
            reviews=reviews,
            index=index,
            observer=AsyncFreezeObserver((), capacity=1, thread_name="test-deadline-observer"),
            sealing=Sealing(),
            settlement=Settlement(),
            research_factory=NoopResearchRuntime,
            publish_freeze=lambda _event: None,
        ),
        config_version="runtime-current",
        shutdown_timeout_seconds=2.0,
    )
    request = CycleRequest(Strategy.TOMORROW, NOW.date(), NOW, "afternoon", 1, "input-initial", True, NOW)
    runtime.start()
    runtime.submit_cycle(request)
    assert runtime.wait_idle(1.0)
    status = runtime.status()
    runtime.stop(ShutdownDeadline.start(1.0))

    current = index.snapshot(Strategy.TOMORROW).current
    assert isinstance(current, ScoredFreeze)
    assert current.stage == "local"
    assert reviews.calls == []
    assert status.local_publish_count == 1
    assert status.hybrid_publish_count == 0
