from __future__ import annotations

import threading
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import timedelta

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
from tests.helpers.shared.configuration import SQLitePolicyFixture
from trader.infra.shutdown import ShutdownDeadline
from trader.infra.workers import BoundedExecutor
from trader.recommendation.application.pipeline.freeze_publish.freeze_observers import AsyncFreezeObserver
from trader.recommendation.application.pipeline.freeze_publish.publication_io import PublicationIoTracker
from trader.recommendation.application.pipeline.freeze_publish.snapshot_publisher import UnifiedFreezeIndex
from trader.recommendation.application.ports.runtime import CycleRequest, FreezeUnavailableError
from trader.recommendation.application.runtime.runtime_dependencies import RuntimeDependencies
from trader.recommendation.application.runtime.scheduler_runtime import SchedulerRuntime
from trader.recommendation.domain.publication.freeze_identity import FreezeOverlay, ScoredFreeze
from trader.recommendation.domain.publication.models import Strategy
from trader.recommendation.infra.persistence.publication_sequence import PublicationSequence
from trader.recommendation.infra.status_projection import RuntimeStatus

pytestmark = [pytest.mark.slow_runtime]


def test_scheduled_requests_reserve_distinct_pairs_above_restarted_publications(tmp_path):
    runtime = RoundCleanupRuntime()
    index = runtime._dependencies.index
    tomorrow, d25 = Strategy.TOMORROW, Strategy.D25
    first = BuildScoredFreeze(tomorrow, sequence=1)
    assert index.publish(first, expected_version=None).accepted
    assert runtime._scheduled_request(tomorrow, NOW, "afternoon").sequence == 3
    assert runtime._scheduled_request(d25, NOW, "afternoon").sequence == 1

    path = tmp_path / "publication.sqlite3"
    policy = SQLitePolicyFixture()
    previous = PublicationSequence(path, sqlite_policy=policy)
    previous.initialize()
    assert previous.allocate() == 1
    restarted = PublicationSequence(path, sqlite_policy=policy)
    restarted.initialize()
    odd, even = restarted.allocate(), restarted.allocate()
    assert odd > 1 and odd % 2 == 1 and even == odd + 1
    assert index.publish(BuildScoredFreeze(tomorrow, sequence=odd), expected_version=first.version).accepted
    assert index.publish(BuildScoredFreeze(d25, sequence=even), expected_version=None).accepted

    barrier = threading.Barrier(4, timeout=5)

    def request(strategy):
        barrier.wait()
        return runtime._scheduled_request(strategy, NOW, "afternoon")

    with ThreadPoolExecutor(max_workers=4) as pool:
        requests = tuple(pool.map(request, (tomorrow, d25) * 4))
    for strategy in (tomorrow, d25):
        numbers = sorted(item.sequence for item in requests if item.strategy is strategy)
        assert numbers == [odd + 2, odd + 4, odd + 6, odd + 8]


@pytest.mark.parametrize("failure", ("overlay", "cas", "event", "observer"))
def test_publication_failure_receipts_reach_http_without_changing_valid_current(failure: str, tmp_path) -> None:
    from trader.http_api.route_services import UnifiedWebServices
    from trader.recommendation.application.pipeline.freeze_publish.draft_index import UnifiedFreezeDraftIndex
    from trader.recommendation.application.pipeline.freeze_publish.event_stream import UnifiedFreezeEventStream
    from trader.recommendation.application.pipeline.freeze_publish.read_only_queries import UnifiedFreezeQueries
    from trader.recommendation.infra.persistence.freeze_records import SQLiteFreezeRecords
    from trader.web import CreateApp

    clock = FixedClock(NOW)
    tracker = PublicationIoTracker(now=clock.now, monotonic=lambda: 1.0)
    index = UnifiedFreezeIndex()
    current = BuildScoredFreeze()
    assert index.publish(current, expected_version=None).accepted
    builder = Freezes()

    class BrokenOverlay(Freezes):
        def initial_overlay(self, value: ScoredFreeze) -> FreezeOverlay:
            raise FreezeUnavailableError("controlled_overlay_failure")

    class StatusReviewer:
        def status(self):
            return {"budget": {"available": True, "limit": 168}}

    def event_sink(_event):
        if failure == "event":
            raise RuntimeError("secret external payload")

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
            cadence=CadenceFixture(NOW),
            market_refresh=DataRefresh(),
            freezes=BrokenOverlay() if failure == "overlay" else builder,
            reviews=SharedReviews(),
            index=index,
            observer=AsyncFreezeObserver((), capacity=1, thread_name="test-publication-failure"),
            sealing=Sealing(),
            settlement=Settlement(),
            research_factory=NoopResearchRuntime,
            publish_freeze=event_sink,
            publication_io=tracker,
        ),
        config_version="runtime-current",
        shutdown_timeout_seconds=2.0,
    )
    # Keeping the observer stopped deterministically models bounded queue rejection.
    candidate = (
        replace(current, sequence=3) if failure != "cas" else replace(current, sequence=1, degraded_reasons=("late",))
    )
    published = runtime._cycles._publish(candidate, hybrid=False)
    if failure in {"overlay", "cas"}:
        assert not published and index.snapshot(Strategy.TOMORROW).current == current
        operation = "current_publish"
    else:
        assert published and index.snapshot(Strategy.TOMORROW).current == candidate
        operation = "freeze_event" if failure == "event" else "observer_enqueue"
    payload = RuntimeStatus(runtime, StatusReviewer(), lambda: {})  # type: ignore[arg-type]
    assert payload["health"]["issue_count"] > 0
    records = SQLiteFreezeRecords((tmp_path) / "freeze.sqlite3", sqlite_policy=SQLitePolicyFixture())
    records.initialize()
    queries = UnifiedFreezeQueries(index, UnifiedFreezeDraftIndex(), records, clock)
    stream = UnifiedFreezeEventStream()
    client = CreateApp(services=UnifiedWebServices(queries, stream, lambda: payload)).test_client()
    status_response = client.get("/api/status")
    assert status_response.status_code == 200
    response = status_response.get_json()
    receipt = next(item for item in response["scheduler"]["publication_io"] if item["operation"] == operation)
    assert receipt["input_count"] == receipt["failed_count"] == 1
    assert receipt["rejected_count"] == receipt["output_count"] == 0
    assert receipt["freeze_version"] == candidate.version
    assert receipt["count_unit"] == "operation" and "rejection_rate" not in receipt
    assert "secret" not in str(receipt) and "items" not in receipt
    assert current.content_hash == BuildScoredFreeze().content_hash
    visible_response = client.get("/api/freezes/tomorrow/current")
    assert visible_response.status_code == 200
    visible = visible_response.get_json()
    expected = current if failure in {"overlay", "cas"} else candidate
    assert visible["freeze_version"] == expected.version
    assert visible["content_hash"] is None


def test_scheduler_atomically_publishes_complete_quotes_for_local_and_hybrid() -> None:
    index = UnifiedFreezeIndex()
    tracker = PublicationIoTracker(now=lambda: NOW, monotonic=lambda: 1.0)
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
            reviews=SharedReviews(),
            index=index,
            observer=AsyncFreezeObserver((), capacity=4, thread_name="test-overlay-observer"),
            sealing=Sealing(),
            settlement=Settlement(),
            research_factory=NoopResearchRuntime,
            publish_freeze=lambda _event: None,
            publication_io=tracker,
        ),
        config_version="runtime-current",
        shutdown_timeout_seconds=2.0,
    )
    request = CycleRequest(
        Strategy.TOMORROW,
        NOW.date(),
        NOW,
        "afternoon",
        1,
        "input-initial",
        True,
        NOW + timedelta(minutes=1),
    )

    runtime.start()
    runtime.submit_cycle(request)
    assert runtime.wait_idle(2.0)
    runtime.stop(ShutdownDeadline.start(2.0))

    snapshot = index.snapshot(Strategy.TOMORROW)
    assert isinstance(snapshot.current, ScoredFreeze)
    assert snapshot.current.stage == "hybrid"
    receipts = runtime.status().publication_io
    assert {item.operation for item in receipts} == {"current_publish", "freeze_event", "observer_enqueue"}
    assert all(item.target.freeze_version == snapshot.current.version for item in receipts)
    assert all(item.output_count == 1 and item.rejected_count == item.failed_count == 0 for item in receipts)
    assert snapshot.overlay is not None
    assert snapshot.overlay.parent_version == snapshot.current.version
    assert snapshot.overlay.quotes == (snapshot.current.items[0].quote,)
    assert snapshot.overlay.quotes[0].amount == 120_000_000.0
    assert snapshot.overlay.quotes[0].turnover_rate == 2.1
    assert snapshot.overlay.quotes[0].market_cap == 12_000_000_000.0


def test_scheduler_publishes_local_before_research_visibility_and_does_not_defer_review() -> None:
    index = UnifiedFreezeIndex()
    reviews = SharedReviews()
    holder: list[object] = []

    class RecordingResearchRuntime(NoopResearchRuntime):
        def __init__(self) -> None:
            self.observed_versions: list[str] = []

        def observe(self, intent, request) -> bool:
            del intent
            current = index.snapshot(request.strategy).current
            assert current is not None
            self.observed_versions.append(current.version)
            return False

    def research_factory():
        research = RecordingResearchRuntime()
        holder.append(research)
        return research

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
            observer=AsyncFreezeObserver((), capacity=4, thread_name="test-research-order-observer"),
            sealing=Sealing(),
            settlement=Settlement(),
            research_factory=research_factory,
            publish_freeze=lambda _event: None,
        ),
        config_version="runtime-current",
        shutdown_timeout_seconds=2.0,
    )
    request = CycleRequest(
        Strategy.TOMORROW,
        NOW.date(),
        NOW,
        "morning_main",
        1,
        "input-initial",
        True,
        NOW + timedelta(minutes=1),
    )

    runtime.start()
    runtime.submit_cycle(request)
    assert runtime.wait_idle(2.0)
    research = holder[0]
    assert isinstance(research, RecordingResearchRuntime)
    assert reviews.calls == [Strategy.TOMORROW]
    assert len(research.observed_versions) == 1
    runtime.stop(ShutdownDeadline.start(2.0))

    current = index.snapshot(Strategy.TOMORROW).current
    assert isinstance(current, ScoredFreeze)
    assert current.stage == "hybrid"


def test_direct_freeze_stream_delivery_survives_a_full_audit_observer_queue() -> None:
    audit_entered = threading.Event()
    audit_release = threading.Event()

    def blocked_audit(_observation) -> None:
        audit_entered.set()
        audit_release.wait(timeout=2.0)

    events = []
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
            reviews=SharedReviews(),
            index=index,
            observer=AsyncFreezeObserver(
                (blocked_audit,),
                capacity=1,
                thread_name="test-full-audit-observer",
            ),
            sealing=Sealing(),
            settlement=Settlement(),
            research_factory=NoopResearchRuntime,
            publish_freeze=events.append,
        ),
        config_version="runtime-current",
        shutdown_timeout_seconds=2.0,
    )
    runtime.start()
    try:
        for sequence in (1, 3, 5):
            runtime.submit_cycle(
                CycleRequest(
                    Strategy.TOMORROW,
                    NOW.date(),
                    NOW + timedelta(milliseconds=sequence),
                    "afternoon",
                    sequence,
                    f"input:{sequence}",
                    False,
                    NOW,
                )
            )
            assert WaitForCondition(
                lambda expected=sequence: (
                    isinstance(index.snapshot(Strategy.TOMORROW).current, ScoredFreeze)
                    and index.snapshot(Strategy.TOMORROW).current.sequence == expected
                )
            )
        assert audit_entered.wait(timeout=1.0)
        assert len(events) == 3
        assert runtime.status().observer_rejection_count >= 1
    finally:
        audit_release.set()
        runtime.stop(ShutdownDeadline.start(2.0))
