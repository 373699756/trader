from __future__ import annotations

from dataclasses import replace
from datetime import date, datetime, timedelta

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
)
from trader.infra.shutdown import ShutdownDeadline
from trader.infra.workers import BoundedExecutor
from trader.recommendation.application.pipeline.freeze_publish.freeze_observers import AsyncFreezeObserver
from trader.recommendation.application.pipeline.freeze_publish.snapshot_publisher import UnifiedFreezeIndex
from trader.recommendation.application.ports.runtime import (
    CycleRequest,
    DataRefreshPendingError,
    DataRefreshUnavailableError,
    RefreshOutcome,
    TradingCalendarUnavailableError,
)
from trader.recommendation.application.runtime.cadence import PipelineTask, ScheduledPipelineTask
from trader.recommendation.application.runtime.runtime_dependencies import RuntimeDependencies
from trader.recommendation.application.runtime.schedule import MarketPhase, SHANGHAI
from trader.recommendation.application.runtime.scheduler_runtime import SchedulerRuntime
from trader.recommendation.domain.publication.models import Strategy
from trader.recommendation.infra.status_projection import RuntimeStatus

pytestmark = [pytest.mark.slow_runtime]


def test_calendar_failure_fails_closed_with_backoff_and_observable_recovery() -> None:
    observed_at = datetime(2026, 8, 11, 10, 0, tzinfo=SHANGHAI)
    clock = FixedClock(observed_at)
    market_refresh = DataRefresh()
    sealing = Sealing()

    class RecoveringCalendar:
        def __init__(self) -> None:
            self.calls = 0

        def is_trading_day(self, _day: date) -> bool:
            self.calls += 1
            if self.calls < 6:
                raise TradingCalendarUnavailableError("provider timeout")
            return True

    calendar = RecoveringCalendar()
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
            calendar=calendar,
            cadence=CadenceFixture(observed_at),
            market_refresh=market_refresh,
            freezes=Freezes(),
            reviews=SharedReviews(),
            index=UnifiedFreezeIndex(),
            observer=AsyncFreezeObserver((), capacity=4, thread_name="test-calendar-observer"),
            sealing=sealing,
            settlement=Settlement(),
            research_factory=NoopResearchRuntime,
            publish_freeze=lambda _event: None,
        ),
        config_version="runtime-current",
        shutdown_timeout_seconds=2.0,
    )

    runtime.start()
    try:
        assert runtime.submit_due(observed_at) == 30.0
        failed = runtime.status()
        assert failed.calendar.state == "unavailable"
        assert failed.calendar.trade_date == observed_at.date()
        assert failed.calendar.is_trading_day is None
        assert failed.calendar.consecutive_failure_count == 1
        assert failed.calendar.next_retry_at == observed_at + timedelta(seconds=30)
        assert failed.last_error_code == "calendar:calendar_unavailable"
        assert market_refresh.task_requests == []
        assert sealing.calls == []

        class StatusReviewer:
            @staticmethod
            def status():
                return {"status": "ready", "budget": {"limit": 168, "used": 0, "remaining": 168}}

        payload = RuntimeStatus(runtime, StatusReviewer(), lambda: {})  # type: ignore[arg-type]
        assert payload["health"] == {"level": "degraded", "issue_count": 1}
        assert payload["scheduler"]["calendar"] == {  # type: ignore[index]
            "generation": 1,
            "discontinuity_reason": "startup",
            "state": "unavailable",
            "trade_date": observed_at.date().isoformat(),
            "is_trading_day": None,
            "consecutive_failure_count": 1,
            "next_retry_at": (observed_at + timedelta(seconds=30)).isoformat(),
        }

        clock.current = observed_at + timedelta(seconds=10)
        assert runtime.submit_due(clock.current) == 20.0
        assert calendar.calls == 1
        assert market_refresh.task_requests == []

        for offset, expected_delay, expected_calls in (
            (30, 60.0, 2),
            (90, 120.0, 3),
            (210, 300.0, 4),
            (510, 300.0, 5),
        ):
            clock.current = observed_at + timedelta(seconds=offset)
            assert runtime.submit_due(clock.current) == expected_delay
            assert calendar.calls == expected_calls
            assert runtime.status().calendar.next_retry_at == clock.current + timedelta(seconds=expected_delay)

        clock.current = observed_at + timedelta(seconds=810)
        runtime.submit_due(clock.current)
        recovered = runtime.status()
        assert calendar.calls == 6
        assert recovered.calendar.state == "ready"
        assert recovered.calendar.is_trading_day is True
        assert recovered.calendar.consecutive_failure_count == 0
        assert recovered.calendar.next_retry_at is None
        assert recovered.last_error_code == ""
        assert recovered.recent_errors[0].recovery_status == "recovered"
    finally:
        runtime.stop(ShutdownDeadline.start(2.0))


def test_refresh_failure_retains_last_valid_freeze_without_cascading_build_failure() -> None:
    class FailingData(DataRefresh):
        fail = True

        def refresh(self, request: CycleRequest) -> None:
            super().refresh(request)
            if self.fail:
                raise DataRefreshUnavailableError("source unavailable")

    class TrackingFreezes(Freezes):
        def __init__(self) -> None:
            self.calls: list[Strategy] = []

        def build_local(self, request: CycleRequest):
            self.calls.append(request.strategy)
            return super().build_local(request)

    index = UnifiedFreezeIndex()
    previous = replace(BuildScoredFreeze(Strategy.TOMORROW, sequence=1), observed_at=NOW - timedelta(minutes=1))
    assert index.publish(previous, expected_version=None).accepted
    freezes = TrackingFreezes()
    market_refresh = FailingData()
    clock = FixedClock(NOW)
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
            market_refresh=market_refresh,
            freezes=freezes,
            reviews=SharedReviews(),
            index=index,
            observer=AsyncFreezeObserver((), capacity=1, thread_name="test-failure-observer"),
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
        NOW.date(),
        NOW,
        "afternoon",
        3,
        "input-initial",
        True,
        NOW + timedelta(minutes=1),
    )
    runtime.start()
    runtime.submit_cycle(request)
    assert runtime.wait_idle(1.0)
    status = runtime.status()

    current = index.snapshot(Strategy.TOMORROW).current
    assert current is previous
    assert freezes.calls == []
    assert status.refresh_failure_count == 1
    assert status.freeze_failure_count == 0
    assert status.review_failure_count == 0
    assert status.local_publish_count == 0
    assert status.hybrid_publish_count == 0
    assert status.strategy_error_codes == (("tomorrow", "refresh:source_unavailable"),)
    assert len(status.recent_errors) == 1
    issue = status.recent_errors[0]
    assert issue.code == "refresh:source_unavailable"
    assert issue.severity == "degraded"
    assert issue.strategy is Strategy.TOMORROW
    assert issue.stage == "refresh"
    assert issue.occurred_at == NOW
    assert issue.last_occurred_at == NOW
    assert issue.count == 1
    assert issue.recovery_status == "active"
    assert issue.resolved_at is None

    class StatusReviewer:
        def status(self):
            return {"status": "ready", "budget": {"limit": 168, "used": 0, "remaining": 168}}

    payload = RuntimeStatus(runtime, StatusReviewer(), lambda: {})  # type: ignore[arg-type]
    assert payload["degraded_reasons"] == ["tomorrow:refresh:source_unavailable"]
    assert payload["health"] == {"level": "degraded", "issue_count": 1}
    assert payload["recent_errors"] == [
        {
            "code": "refresh:source_unavailable",
            "severity": "degraded",
            "strategy": "tomorrow",
            "stage": "refresh",
            "task": None,
            "occurred_at": NOW.isoformat(),
            "last_occurred_at": NOW.isoformat(),
            "count": 1,
            "recovery_status": "active",
            "resolved_at": None,
        }
    ]
    assert payload["runtime_version"] == "runtime-current"
    assert payload["scheduler"]["freeze_failure_count"] == 0  # type: ignore[index]
    assert payload["scheduler"]["cadence"]["started_at"] == NOW.isoformat()  # type: ignore[index]
    assert payload["scheduler"]["control"] == {  # type: ignore[index]
        "running": True,
        "inflight": 0,
        "rejected_count": 0,
    }
    assert payload["scheduler"]["freeze_completed_count"] == 0  # type: ignore[index]
    assert payload["scheduler"]["seal_failure_count"] == 0  # type: ignore[index]

    market_refresh.fail = False
    clock.current = NOW + timedelta(minutes=1)
    runtime.submit_cycle(replace(request, sequence=5, input_version="input-latest", allow_review=False))
    assert runtime.wait_idle(1.0)
    recovered = runtime.status()
    runtime.stop(ShutdownDeadline.start(1.0))

    assert recovered.strategy_error_codes == ()
    assert recovered.last_error_code == ""
    assert recovered.recent_errors[0].recovery_status == "recovered"
    assert recovered.recent_errors[0].resolved_at == NOW + timedelta(minutes=1)


def test_successful_data_task_recovers_only_its_own_refresh_issue() -> None:
    class FailingTasks(DataRefresh):
        failing_tasks = {PipelineTask.FULL_MARKET, PipelineTask.CANDIDATE_QUOTES}
        pending = True

        def refresh_task(self, request) -> RefreshOutcome:
            if self.pending:
                raise DataRefreshPendingError("history_projection_loading")
            if request.task in self.failing_tasks:
                raise DataRefreshUnavailableError("history_projection_loading")
            return super().refresh_task(request)

    class StatusReviewer:
        def status(self):
            return {"status": "ready", "budget": {"limit": 168, "used": 0, "remaining": 168}}

    market_refresh = FailingTasks()
    clock = FixedClock(NOW)
    runtime = SchedulerRuntime(
        RuntimeDependencies(
            control_pool=BoundedExecutor(
                worker_count=2,
                urgent_worker_count=1,
                queue_capacity=4,
                thread_name_prefix="test-task-issue-control",
            ),
            clock=clock,
            calendar=TradingCalendar(),
            cadence=CadenceFixture(NOW),
            market_refresh=market_refresh,
            freezes=Freezes(),
            reviews=SharedReviews(),
            index=UnifiedFreezeIndex(),
            observer=AsyncFreezeObserver((), capacity=1, thread_name="test-task-issue-observer"),
            sealing=Sealing(),
            settlement=Settlement(),
            research_factory=NoopResearchRuntime,
            publish_freeze=lambda _event: None,
        ),
        config_version="runtime-current",
        shutdown_timeout_seconds=2.0,
    )
    full_market = ScheduledPipelineTask(PipelineTask.FULL_MARKET, NOW, MarketPhase.BEFORE_CLOSE)
    candidate_quotes = ScheduledPipelineTask(PipelineTask.CANDIDATE_QUOTES, NOW, MarketPhase.BEFORE_CLOSE)
    runtime.start()
    try:
        runtime._process_pipeline_task(full_market)
        assert runtime.status().refresh_failure_count == 0
        assert runtime.status().recent_errors == ()
        market_refresh.pending = False
        runtime._process_pipeline_task(full_market)
        runtime._process_pipeline_task(full_market)
        runtime._process_pipeline_task(candidate_quotes)
        failed = runtime.status()
        assert failed.refresh_failure_count == 3
        assert len(failed.recent_errors) == 2
        assert next(issue for issue in failed.recent_errors if issue.task is PipelineTask.FULL_MARKET).count == 2
        payload = RuntimeStatus(runtime, StatusReviewer(), lambda: {})
        assert {issue["task"]: issue["count"] for issue in payload["recent_errors"]} == {
            "full_market": 2, "candidate_quotes": 1,
        }

        market_refresh.failing_tasks = {PipelineTask.CANDIDATE_QUOTES}
        clock.current = NOW + timedelta(minutes=1)
        runtime._process_pipeline_task(full_market)
        assert runtime.wait_idle(1.0)
        recovered = runtime.status()
        issues = {issue.task: issue for issue in recovered.recent_errors}
        assert issues[PipelineTask.FULL_MARKET].recovery_status == "recovered"
        assert issues[PipelineTask.FULL_MARKET].resolved_at == clock.current
        assert issues[PipelineTask.CANDIDATE_QUOTES].recovery_status == "active"

        payload = RuntimeStatus(runtime, StatusReviewer(), lambda: {})  # type: ignore[arg-type]
        assert payload["health"]["issue_count"] == 1
        assert sum(issue["recovery_status"] == "active" for issue in payload["recent_errors"]) == 1

        market_refresh.failing_tasks = set()
        clock.current = NOW + timedelta(minutes=2)
        runtime._process_pipeline_task(candidate_quotes)
        payload = RuntimeStatus(runtime, StatusReviewer(), lambda: {})  # type: ignore[arg-type]
        assert payload["health"]["issue_count"] == 0
        assert all(issue["recovery_status"] == "recovered" for issue in payload["recent_errors"])
    finally:
        runtime.stop(ShutdownDeadline.start(2.0))


def test_successful_hybrid_publish_recovers_freeze_path_issues() -> None:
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
            index=UnifiedFreezeIndex(),
            observer=AsyncFreezeObserver((), capacity=1, thread_name="test-hybrid-recovery-observer"),
            sealing=Sealing(),
            settlement=Settlement(),
            research_factory=NoopResearchRuntime,
            publish_freeze=lambda _event: None,
        ),
        config_version="runtime-current",
        shutdown_timeout_seconds=2.0,
    )
    runtime._record_failure("review", "review_unavailable", Strategy.TOMORROW)

    runtime._record_publish(hybrid=True, event=None, identity=BuildScoredFreeze(Strategy.TOMORROW))
    status = runtime.status()
    runtime.stop(ShutdownDeadline.start(1.0))

    assert status.hybrid_publish_count == 1
    assert status.strategy_error_codes == ()
    assert status.last_error_code == ""
    assert status.recent_errors[0].recovery_status == "recovered"
    assert status.recent_errors[0].resolved_at == NOW


def test_runtime_error_history_is_bounded_and_repeated_failures_are_coalesced() -> None:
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
            index=UnifiedFreezeIndex(),
            observer=AsyncFreezeObserver((), capacity=1, thread_name="test-error-history-observer"),
            sealing=Sealing(),
            settlement=Settlement(),
            research_factory=NoopResearchRuntime,
            publish_freeze=lambda _event: None,
        ),
        config_version="runtime-current",
        shutdown_timeout_seconds=2.0,
    )

    runtime._record_failure("refresh", "source_unavailable", Strategy.TOMORROW)
    runtime._record_failure("refresh", "source_unavailable", Strategy.TOMORROW)
    assert runtime.status().recent_errors[0].count == 2
    for index in range(25):
        runtime._record_failure("settlement", f"failure_{index}")

    status = runtime.status()
    runtime.stop(ShutdownDeadline.start(1.0))

    assert len(status.recent_errors) == 20
    assert status.recent_errors[0].code == "settlement:failure_24"
    assert all(issue.code != "refresh:source_unavailable" for issue in status.recent_errors)


def test_successful_publish_does_not_recover_an_unrelated_freeze_failure() -> None:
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
            index=UnifiedFreezeIndex(),
            observer=AsyncFreezeObserver((), capacity=1, thread_name="test-freeze-issue-observer"),
            sealing=Sealing(),
            settlement=Settlement(),
            research_factory=NoopResearchRuntime,
            publish_freeze=lambda _event: None,
        ),
        config_version="runtime-current",
        shutdown_timeout_seconds=2.0,
    )
    runtime._record_failure("seal", "freeze_unavailable", Strategy.TOMORROW)
    runtime._record_failure("freeze", "freeze_unavailable", Strategy.TOMORROW)
    assert runtime.status().freeze_failure_count == 1
    assert runtime.status().seal_failure_count == 1
    request = CycleRequest(
        Strategy.TOMORROW,
        NOW.date(),
        NOW,
        "afternoon",
        1,
        "input-initial",
        False,
        NOW + timedelta(minutes=1),
    )

    runtime.start()
    runtime.submit_cycle(request)
    assert runtime.wait_idle(1.0)
    status = runtime.status()
    runtime.stop(ShutdownDeadline.start(1.0))

    seal_issue = next(issue for issue in status.recent_errors if issue.stage == "seal")
    assert seal_issue.recovery_status == "active"
    assert seal_issue.severity == "error"
    assert status.strategy_error_codes == (("tomorrow", "seal:freeze_unavailable"),)
