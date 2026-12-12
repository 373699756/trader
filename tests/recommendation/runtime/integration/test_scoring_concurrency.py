from __future__ import annotations

import threading
import time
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
    RoundCleanupRuntime,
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
from trader.recommendation.application.ports.runtime import (
    CycleRequest,
    DataRefreshUnavailableError,
    FreezeUnavailableError,
    HeadInputFailure,
)
from trader.recommendation.application.runtime.cadence import PipelineTask, ScheduledPipelineTask
from trader.recommendation.application.runtime.recommendation_round import RecommendationRounds
from trader.recommendation.application.runtime.runtime_dependencies import RuntimeDependencies
from trader.recommendation.application.runtime.schedule import MarketPhase, SHANGHAI
from trader.recommendation.application.runtime.scheduler_runtime import SchedulerRuntime
from trader.recommendation.domain.publication.freeze_identity import ScoredFreeze
from trader.recommendation.domain.publication.models import Strategy

pytestmark = [pytest.mark.slow_runtime]


def test_slow_hybrid_review_does_not_block_a_newer_local_score() -> None:
    review_started = threading.Event()
    release_review = threading.Event()

    class BlockingReviews(SharedReviews):
        def build_hybrid(self, local: ScoredFreeze, request: CycleRequest) -> ScoredFreeze:
            review_started.set()
            assert release_review.wait(2.0)
            return super().build_hybrid(local, request)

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
            reviews=BlockingReviews(),
            index=index,
            observer=AsyncFreezeObserver((), capacity=4, thread_name="test-async-review-observer"),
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
        NOW.date(),
        NOW,
        "afternoon",
        1,
        "input-initial",
        True,
        NOW + timedelta(minutes=1),
    )
    second = replace(
        first,
        observed_at=NOW + timedelta(seconds=1),
        sequence=3,
        input_version="input-latest",
        allow_review=False,
    )

    runtime.start()
    try:
        runtime.submit_cycle(first)
        assert review_started.wait(1.0)
        runtime.submit_cycle(second)
        assert WaitForCondition(
            lambda: (
                isinstance(index.snapshot(Strategy.TOMORROW).current, ScoredFreeze)
                and index.snapshot(Strategy.TOMORROW).current.sequence == 3
            )
        )
    finally:
        release_review.set()
        assert runtime.wait_idle(2.0)
        runtime.stop(ShutdownDeadline.start(2.0))

    current = index.snapshot(Strategy.TOMORROW).current
    assert isinstance(current, ScoredFreeze)
    assert current.sequence == 3
    assert current.stage == "local"


@pytest.mark.parametrize("bad_strategy", (Strategy.TOMORROW, Strategy.D25))
@pytest.mark.parametrize("failure", ("head_scoring", "head_inputs", "head_overlay", "market_cut"))
def test_scoring_wave_isolates_head_failures_but_requires_shared_market_cut(bad_strategy, failure) -> None:
    observed_at = datetime(2026, 8, 11, 10, 0, tzinfo=SHANGHAI)
    index = UnifiedFreezeIndex()
    originals = (BuildScoredFreeze(Strategy.TOMORROW), BuildScoredFreeze(Strategy.D25))
    for original in originals:
        assert index.publish(original, expected_version=None).accepted

    class FaultedInputs(DataRefresh):
        def refresh_round_heads(self, requests):
            if failure == "market_cut":
                raise DataRefreshUnavailableError("market_snapshot_unavailable")
            super().refresh_round_heads(requests)
            return (HeadInputFailure(bad_strategy, "discovery_population_unavailable"),) if failure == "head_inputs" else ()

    class FaultedFreezes(Freezes):
        def build_local(self, request: CycleRequest):
            if request.strategy is bad_strategy and failure == "head_scoring":
                raise FreezeUnavailableError("private_model_trace")
            return super().build_local(request)

        def initial_overlay(self, local):
            if local.strategy is bad_strategy and failure == "head_overlay":
                raise FreezeUnavailableError("freeze_quote_unavailable")
            return super().initial_overlay(local)

    batch_events = []
    rounds = RecommendationRounds(publish_batch_event=lambda seq, events, gaps: batch_events.append((seq, events, gaps)))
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
            market_refresh=FaultedInputs(),
            freezes=FaultedFreezes(),
            reviews=SharedReviews(),
            index=index,
            observer=AsyncFreezeObserver((), capacity=4, thread_name="test-paired-failure-observer"),
            sealing=Sealing(),
            settlement=Settlement(),
            research_factory=NoopResearchRuntime,
            publish_freeze=lambda _event: None,
            rounds=rounds,
        ),
        config_version="runtime-current",
        shutdown_timeout_seconds=2.0,
    )
    runtime.start()
    try:
        runtime.submit_due(observed_at)
        assert runtime.wait_idle(2.0)
    finally:
        runtime.stop(ShutdownDeadline.start(2.0))
    if failure == "market_cut":
        assert not batch_events
        assert tuple(index.snapshot(item.strategy).current for item in originals) == originals
        assert all(index.snapshot(item.strategy).head_gap is None for item in originals)
        return
    assert len(batch_events) == 1
    _, events, gaps = batch_events[0]
    retained = index.snapshot(bad_strategy)
    healthy = next(item for item in originals if item.strategy is not bad_strategy)
    healthy_view = index.snapshot(healthy.strategy)
    assert healthy_view.current != healthy and healthy_view.head_gap is None
    assert retained.current == next(item for item in originals if item.strategy is bad_strategy)
    assert retained.head_gap is not None
    assert retained.head_gap.reason == {
        "head_scoring": "freeze_unavailable",
        "head_inputs": "discovery_population_unavailable",
        "head_overlay": "freeze_quote_unavailable",
    }[failure]
    assert gaps == (("default", (retained.head_gap,)),)
    assert tuple(event.strategy for _, profiles in events for event in profiles) == (healthy.strategy,)


def test_scoring_wave_uses_captured_pair_when_live_source_advances() -> None:
    observed_at = datetime(2026, 8, 11, 10, 0, tzinfo=SHANGHAI)
    index = UnifiedFreezeIndex()
    originals = (BuildScoredFreeze(Strategy.TOMORROW), BuildScoredFreeze(Strategy.D25))
    for original in originals:
        assert index.publish(original, expected_version=None).accepted

    class ChangingData(DataRefresh):
        def __init__(self) -> None:
            super().__init__()
            self.epoch = "initial"

        def scoring_epoch(self) -> str:
            return self.epoch

        def refresh(self, request: CycleRequest) -> None:
            super().refresh(request)
            if request.strategy is Strategy.D25:
                self.epoch = "new-input"

    market_refresh = ChangingData()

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
            freezes=Freezes(),
            reviews=SharedReviews(),
            index=index,
            observer=AsyncFreezeObserver((), capacity=4, thread_name="test-source-epoch-observer"),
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
        assert runtime.wait_idle(2.0)
    finally:
        runtime.stop(ShutdownDeadline.start(2.0))
    assert all(index.snapshot(item.strategy).current != item for item in originals)
    assert runtime.status().last_error_code != "freeze:paired_input_epoch_mismatch"
    assert all(request in market_refresh.released_requests for request in market_refresh.requests)


@pytest.mark.parametrize("finish_after_close", (False, True))
def test_scoring_wave_blocks_next_collection_until_current_publication_finishes(finish_after_close) -> None:
    observed_at = datetime(2026, 8, 11, 14, 59, 49, tzinfo=SHANGHAI)
    clock = FixedClock(observed_at)
    entered = threading.Event()
    release = threading.Event()

    class ChangingAfterCutData(DataRefresh):
        def __init__(self) -> None:
            super().__init__()
            self.epoch = "initial"

        def scoring_epoch(self) -> str:
            return self.epoch

    market_refresh = ChangingAfterCutData()

    class BlockingD25(Freezes):
        def __init__(self) -> None:
            self.built: list[Strategy] = []

        def build_local(self, request: CycleRequest):
            if request.strategy is Strategy.LONG:
                return super().build_local(request)
            if request.strategy is Strategy.D25:
                entered.set()
                assert release.wait(2.0)
            self.built.append(request.strategy)
            local = super().build_local(request)
            assert isinstance(local, ScoredFreeze)
            return replace(local, input_versions=(("market", f"native-market:{request.strategy.value}"),))

    freezes = BlockingD25()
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
            cadence=CadenceFixture(observed_at),
            market_refresh=market_refresh,
            freezes=freezes,
            reviews=SharedReviews(),
            index=index,
            observer=AsyncFreezeObserver((), capacity=4, thread_name="test-overlap-observer"),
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
        runtime._dispatch_pipeline_task(
            ScheduledPipelineTask(PipelineTask.SCORE, observed_at, MarketPhase.BEFORE_CLOSE)
        )
        assert entered.wait(1.0)
        runtime._dispatch_pipeline_task(
            ScheduledPipelineTask(PipelineTask.SCORE, observed_at + timedelta(seconds=10), MarketPhase.BEFORE_CLOSE)
        )
        runtime.submit_due(observed_at + timedelta(seconds=1))
        assert market_refresh.task_requests == []
        market_refresh.epoch = "new-input-after-cut"
        score_lane = next(lane for lane in runtime.status().task_lanes if lane.name == "trader-task-score-wave")
        assert score_lane.offered_count == 1
        assert score_lane.running and not score_lane.pending
        if finish_after_close:
            clock.current = observed_at.replace(hour=15, minute=0, second=0)
        release.set()
        assert runtime.wait_idle(2.0)
    finally:
        release.set()
        runtime.stop(ShutdownDeadline.start(2.0))
    expected = [Strategy.TOMORROW, Strategy.D25]
    assert freezes.built == expected
    if finish_after_close:
        assert all(index.snapshot(strategy).current is None for strategy in expected)
    else:
        assert all(isinstance(index.snapshot(strategy).current, ScoredFreeze) for strategy in expected)


def test_tomorrow_lane_progresses_while_d25_lane_is_blocked() -> None:
    d25_entered = threading.Event()
    d25_release = threading.Event()

    class BlockingFreezes(Freezes):
        def build_local(self, request: CycleRequest):
            if request.strategy is Strategy.D25:
                d25_entered.set()
                d25_release.wait(timeout=1.0)
            return super().build_local(request)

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
            freezes=BlockingFreezes(),
            reviews=SharedReviews(),
            index=index,
            observer=AsyncFreezeObserver((), capacity=1, thread_name="test-reserved-observer"),
            sealing=Sealing(),
            settlement=Settlement(),
            research_factory=NoopResearchRuntime,
            publish_freeze=lambda _event: None,
        ),
        config_version="runtime-current",
        shutdown_timeout_seconds=2.0,
    )
    runtime.start()
    d25 = CycleRequest(Strategy.D25, NOW.date(), NOW, "afternoon", 1, "d25-fixture", True, NOW)
    tomorrow = replace(d25, strategy=Strategy.TOMORROW, input_version="tomorrow-fixture")
    runtime.submit_cycle(d25)
    assert d25_entered.wait(timeout=1.0)
    runtime.submit_cycle(tomorrow)

    try:
        assert WaitForCondition(lambda: index.snapshot(Strategy.TOMORROW).current is not None)
        assert index.snapshot(Strategy.D25).current is None
    finally:
        d25_release.set()
        runtime.stop(ShutdownDeadline.start(2.0))


def test_newer_same_strategy_cycle_does_not_starve_first_current_publication() -> None:
    first_entered = threading.Event()
    release_first = threading.Event()

    class BlockingFirstFreeze(Freezes):
        def build_local(self, request: CycleRequest):
            if request.sequence == 1:
                first_entered.set()
                release_first.wait(timeout=1.0)
            return super().build_local(request)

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
            clock=FixedClock(NOW),
            calendar=TradingCalendar(),
            cadence=CadenceFixture(NOW),
            market_refresh=DataRefresh(),
            freezes=BlockingFirstFreeze(),
            reviews=SharedReviews(),
            index=index,
            observer=AsyncFreezeObserver((), capacity=2, thread_name="test-superseded-observer"),
            sealing=Sealing(),
            settlement=Settlement(),
            research_factory=NoopResearchRuntime,
            publish_freeze=published.append,
        ),
        config_version="runtime-current",
        shutdown_timeout_seconds=2.0,
    )
    first = CycleRequest(Strategy.TOMORROW, NOW.date(), NOW, "afternoon", 1, "input-initial", False, NOW)
    second = replace(
        first,
        observed_at=NOW + timedelta(seconds=1),
        sequence=3,
        input_version="input-latest",
    )
    runtime.start()
    runtime.submit_cycle(first)
    assert first_entered.wait(timeout=1.0)
    runtime.submit_cycle(second)
    release_first.set()

    try:
        assert runtime.wait_idle(2.0)
        current = index.snapshot(Strategy.TOMORROW).current
        assert isinstance(current, ScoredFreeze)
        assert current.sequence == 3
        assert [event.projection.sequence for event in published if event.projection is not None] == [1, 3]
        assert runtime.status().local_publish_count == 2
    finally:
        release_first.set()
        runtime.stop(ShutdownDeadline.start(2.0))


@pytest.mark.parametrize("outcome", ("ready", "failure"))
def test_status_waiting_for_input_quality_does_not_hold_scheduler_lock(monkeypatch, record_property, outcome) -> None:
    runtime = RoundCleanupRuntime()
    before = runtime.status()
    entered, release, updated = threading.Event(), threading.Event(), threading.Event()
    observations, errors = [], []

    def input_quality_status():
        entered.set()
        assert release.wait(10), "test input quality reader was not released"
        if outcome == "failure":
            raise RuntimeError("controlled_quality_unavailable")
        return ()

    def read_status():
        try:
            observations.append(runtime.status())
        except RuntimeError as exc:
            errors.append(exc)

    def record_failure():
        runtime._record_failure("refresh", "controlled_input_wait", Strategy.TOMORROW)
        updated.set()

    monkeypatch.setattr(runtime._dependencies.freezes, "input_quality_status", input_quality_status)
    reader = threading.Thread(target=read_status)
    recorder = threading.Thread(target=record_failure)
    reader.start()
    try:
        assert entered.wait(5), "test input quality reader was not reached"
        started = time.perf_counter()
        recorder.start()
        responsive = updated.wait(1)
        record_property("scheduler_update_wait_seconds", time.perf_counter() - started)
        record_property("scheduler_updated_during_quality_wait", responsive)
        assert responsive, "read-only dependency wait held the scheduler state lock"
        assert reader.is_alive(), "the read-only request must still wait for its dependency"
    finally:
        release.set()
        reader.join(5)
        if recorder.ident is not None:
            recorder.join(5)
        assert not reader.is_alive() and not recorder.is_alive()
        runtime.stop(ShutdownDeadline.start(2.0))
    if outcome == "failure":
        assert not observations and len(errors) == 1
        assert str(errors[0]) == "controlled_quality_unavailable"
    else:
        assert not errors and len(observations) == 1
        observed = observations[0]
        assert observed.refresh_failure_count == 1
        assert observed.last_error_code == "refresh:controlled_input_wait"
        assert observed.strategy_error_codes == (("tomorrow", "refresh:controlled_input_wait"),)
        assert len(observed.recent_errors) == 1
        assert observed.recent_errors[0].code == observed.last_error_code
        assert replace(
            observed,
            refresh_failure_count=before.refresh_failure_count,
            last_error_code=before.last_error_code,
            strategy_error_codes=before.strategy_error_codes,
            recent_errors=before.recent_errors,
        ) == before
