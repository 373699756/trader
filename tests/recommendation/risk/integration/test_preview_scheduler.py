from __future__ import annotations

from itertools import combinations

import threading
from dataclasses import replace
from datetime import timedelta

import pytest

from tests.helpers.recommendation.runtime.scheduler import FixedClock, Freezes, NoopResearchRuntime, Sealing, Settlement
from tests.helpers.recommendation.runtime.long_runtime import LongQuotes, BuildLongRuntime
from tests.helpers.recommendation.risk.preview_cycle import PreviewData, BuildPreviewDependencies
from tests.helpers.recommendation.publication.preview_identity import MARKET_DATE, STARTED_AT, BuildPreviewFreeze
from trader.infra.shutdown import ShutdownDeadline
from trader.recommendation.application.ports.runtime import (
    CycleRequest,
    DataRefreshPendingError,
    DataRefreshUnavailableError,
    FreezeUnavailableError,
    ReviewUnavailableError,
)
from trader.recommendation.application.runtime.cadence import PipelineTask
from trader.recommendation.application.runtime.run_scope import RecommendationRunScope
from trader.recommendation.application.runtime.recommendation_round import RecommendationRounds
from trader.recommendation.application.runtime.scheduler_runtime import SchedulerRuntime
from trader.recommendation.domain.publication.freeze_identity import LongProjection, ScoredFreeze
from trader.recommendation.domain.publication.models import Strategy
from trader.recommendation.application.pipeline.freeze_publish.snapshot_publisher import UnifiedFreezeIndex


class PreviewFreezes(Freezes):
    def build_local(self, request: CycleRequest) -> ScoredFreeze:
        return replace(
            BuildPreviewFreeze(strategy=request.strategy),
            observed_at=request.observed_at,
            sequence=request.sequence,
            preview_context=request.preview_context,
        )


class RejectResearch(NoopResearchRuntime):
    def observe(self, intent, request) -> bool:
        raise AssertionError("preview must not start persistent company research")


def test_peer_waiting_in_shared_collection_retries_when_other_profile_inputs_are_pending():
    entered = threading.Event()
    deferred = [False]
    rounds = RecommendationRounds()
    transaction = threading.RLock()
    events = []
    runtimes = []

    class SharedData(PreviewData):
        def __init__(self, profile):
            super().__init__()
            self.profile = profile

        def prepare_preview(self, context):
            if self.profile == "v5" and not deferred[0]:
                assert entered.wait(3)
                deferred[0] = True
                raise DataRefreshPendingError("history_projection_pending")
            super().prepare_preview(context)

        def refresh_task(self, request):
            if request.task is PipelineTask.FULL_MARKET:
                entered.set()
                request.round_inputs.inputs.market.collect(self.profile, (), lambda _codes: ())
            return super().refresh_task(request)

    for profile in ("v1", "v5"):
        deps = BuildPreviewDependencies(SharedData(profile))
        scope = RecommendationRunScope(True, lambda: None, lambda: (MARKET_DATE,), deps.clock.now, lambda: "preview-a")
        deps = replace(deps, rounds=rounds, round_profile=profile, freezes=PreviewFreezes(), run_scope=scope,
                       index=UnifiedFreezeIndex(transaction_lock=transaction), publish_freeze=events.append)
        runtimes.append(SchedulerRuntime(deps, config_version="shared", shutdown_timeout_seconds=2))
    try:
        for runtime in runtimes:
            runtime.start()
            runtime.submit_due()
        assert all(runtime.wait_idle(3) for runtime in runtimes)
        assert all(runtime.status().preview_state == "waiting_inputs" for runtime in runtimes)
        assert rounds.status().finished and rounds.status().outcome == "waiting_inputs"
        for runtime in runtimes:
            runtime.submit_due()
        assert all(runtime.wait_idle(3) for runtime in runtimes)
        assert all(runtime.status().preview_state == "ready" for runtime in runtimes), [
            (runtime.status().preview_state, runtime.status().preview_error) for runtime in runtimes
        ]
        assert rounds.status().finished and rounds.status().outcome == "published"
    finally:
        for runtime in runtimes:
            assert runtime.stop(ShutdownDeadline.start(3)).completed


@pytest.mark.parametrize("outcome", ("ready", "failed", "timeout", "pending"))
@pytest.mark.parametrize("profiles", [
    group for size in range(1, 5) for group in combinations(("v1", "v2", "v3", "v5"), size)
])
def test_preview_subset_publishes_only_a_complete_round(outcome, profiles):
    elapsed = [0.0]
    events = []
    rounds = RecommendationRounds(
        monotonic=lambda: elapsed[0], publish_batch_event=lambda sequence, batch, gaps: events.append((sequence, batch, gaps))
    )
    transaction = threading.RLock()
    fast_ready, slow_ready, release = threading.Event(), threading.Event(), threading.Event()
    pending_once = [True]

    class FastFreezes(PreviewFreezes):
        def initial_overlay(self, identity):
            result = super().initial_overlay(identity)
            if identity.strategy is Strategy.D25:
                fast_ready.set()
            return result

    class SlowFreezes(PreviewFreezes):
        def build_local(self, request):
            if request.strategy is Strategy.D25:
                slow_ready.set()
                assert release.wait(3.0)
                if outcome == "failed":
                    raise FreezeUnavailableError("preview_model_unavailable")
                if outcome == "pending" and pending_once[0]:
                    pending_once[0] = False
                    raise DataRefreshPendingError("preview_inputs_pending")
            return super().build_local(request)

    runtimes = []
    for profile in profiles:
        builder = SlowFreezes() if profile == profiles[-1] else FastFreezes()
        deps = BuildPreviewDependencies(PreviewData())
        scope = RecommendationRunScope(
            True, lambda: None, lambda: (MARKET_DATE,), deps.clock.now, lambda: "preview-a"
        )
        deps = replace(
            deps, rounds=rounds, round_profile=profile, freezes=builder, run_scope=scope,
            index=UnifiedFreezeIndex(transaction_lock=transaction),
            publish_freeze=lambda _: None,
        )
        runtime = SchedulerRuntime(deps, config_version="preview-subset", shutdown_timeout_seconds=2.0)
        runtimes.append(runtime)
    try:
        for runtime in runtimes:
            runtime.start()
            runtime.submit_due()
        assert slow_ready.wait(3.0)
        if len(profiles) > 1:
            assert fast_ready.wait(3.0)
        assert not events
        for runtime in runtimes:
            assert all(runtime._dependencies.index.snapshot(strategy).current is None for strategy in (Strategy.TOMORROW, Strategy.D25))
        if outcome == "timeout":
            elapsed[0] = 120.0
        release.set()
        assert all(runtime.wait_idle(3.0) for runtime in runtimes)
        publishes = outcome in {"ready", "failed"}
        assert len(events) == int(publishes)
        round_status = rounds.status()
        assert round_status.finished
        assert round_status.profiles == profiles
        assert round_status.database.connection_attempts == round_status.database.statements == 0
        assert round_status.database.worker_inflight == 0
        for profile, runtime in zip(profiles, runtimes, strict=True):
            failed_head = outcome == "failed" and profile == profiles[-1]
            if outcome == "pending":
                expected_state = "waiting_inputs"
            else:
                expected_state = "ready" if publishes and not failed_head else "failed"
            assert runtime.status().preview_state == expected_state
            for strategy in (Strategy.TOMORROW, Strategy.D25):
                snapshot = runtime._dependencies.index.snapshot(strategy)
                has_gap = failed_head and strategy is Strategy.D25
                assert (snapshot.current is not None) == (publishes and not has_gap)
                assert (snapshot.head_gap is not None) == has_gap
                assert snapshot.formal is None
            requests = runtime._dependencies.market_refresh.preview_requests
            assert all(request.round_deadline == STARTED_AT + timedelta(seconds=120) for request in requests)
        if events:
            assert {profile for profile, _ in events[0][1]} == set(profiles)
            assert tuple(
                (profile, gap.strategy) for profile, gaps in events[0][2] for gap in gaps
            ) == (((profiles[-1], Strategy.D25),) if outcome == "failed" else ())
        if outcome == "pending":
            for runtime in runtimes:
                runtime.submit_due()
            assert all(runtime.wait_idle(3.0) for runtime in runtimes)
            assert all(runtime.status().preview_state == "ready" for runtime in runtimes)
            assert len(events) == 1
    finally:
        release.set()
        for runtime in runtimes:
            assert runtime.stop(ShutdownDeadline.start(3.0)).completed


@pytest.mark.parametrize("model_ready", (False, True))
def test_long_close_refresh_is_independent_of_short_model_preparation(application_feature_factory, model_ready):
    class ModelData(PreviewData):
        def prepare_preview(self, context):
            if not model_ready:
                raise DataRefreshUnavailableError("production_model_contract_conflict")
            super().prepare_preview(context)

    deps = BuildPreviewDependencies(ModelData())

    def prepare_calendar():
        deps.clock.current += timedelta(seconds=5)

    scope = RecommendationRunScope(
        True, prepare_calendar, lambda: (MARKET_DATE, MARKET_DATE.replace(day=26)), deps.clock.now, lambda: "preview-a"
    )
    close = STARTED_AT.replace(day=23, hour=15)
    feature = application_feature_factory("600001", STARTED_AT)
    feature = replace(feature, quote=replace(feature.quote, source_time=close, pct_change=1.75))
    quotes = LongQuotes([(feature,)])
    long_runtime, index = BuildLongRuntime(quotes, completed_at=STARTED_AT)
    runtime = SchedulerRuntime(
        replace(
            deps,
            run_scope=scope,
            long_quotes=long_runtime,
            index=index,
            freezes=PreviewFreezes(),
            publish_freeze=lambda _: None,
        ),
        config_version="preview-fixture",
        shutdown_timeout_seconds=2.0,
    )
    try:
        long_runtime.start()
        runtime.start()
        runtime.submit_due()
        assert runtime.wait_idle(3.0) and long_runtime.wait_idle(3.0)
        assert runtime.status().preview_state == ("ready" if model_ready else "failed")
        snapshot = index.snapshot(Strategy.LONG)
        assert isinstance(snapshot.current, LongProjection)
        assert snapshot.current.items[0].pct_change == 1.75
        assert snapshot.current.items[0].source_time == close
        assert snapshot.formal is None and quotes.contexts == [scope.preview]
        assert quotes.calls[0][1] == deps.clock.now()
        runtime.submit_due()
        assert long_runtime.wait_idle(3.0)
        assert len(quotes.calls) == 1
        assert not deps.sealing.calls and not deps.settlement.calls
    finally:
        assert runtime.stop(ShutdownDeadline.start(3.0)).completed
        assert long_runtime.stop(wait=True, deadline=ShutdownDeadline.start(3.0)).completed


def test_saturday_after_close_runs_one_preview_without_freeze_settlement_or_evidence() -> None:
    market_refresh = PreviewData()
    clock = FixedClock(STARTED_AT.replace(hour=16))
    scope = RecommendationRunScope(
        True, lambda: None, lambda: (MARKET_DATE, MARKET_DATE.replace(day=26)), clock.now, lambda: "preview-a"
    )
    published = []
    deps = replace(
        BuildPreviewDependencies(market_refresh),
        clock=clock,
        freezes=PreviewFreezes(),
        research_factory=RejectResearch,
        publish_freeze=published.append,
        rounds=RecommendationRounds(monotonic=lambda: 0.0, publish_batch_event=lambda _sequence, events, _head_gaps: published.append(events)),
        run_scope=scope,
    )
    runtime = SchedulerRuntime(deps, config_version="preview-fixture", shutdown_timeout_seconds=2.0)
    try:
        assert runtime.start()
        assert runtime.submit_due() == 1.0
        assert runtime.wait_idle(3.0)
        status = runtime.status()
        assert status.preview_state == "ready" and status.preview_error is None
        assert status.preview_context is scope.preview and scope.is_preview
        assert len(market_refresh.contexts) == 1
        assert [request.task for request in market_refresh.preview_requests] == [
            PipelineTask.FULL_MARKET,
            PipelineTask.INDUSTRY_HEAT,
            PipelineTask.CANDIDATE_QUOTES,
            PipelineTask.INTRADAY_TAIL,
        ]
        assert len(deps.reviews.calls) == 2
        assert set(deps.reviews.calls) == {Strategy.TOMORROW, Strategy.D25}
        for strategy in (Strategy.TOMORROW, Strategy.D25):
            snapshot = deps.index.snapshot(strategy)
            assert isinstance(snapshot.current, ScoredFreeze)
            assert snapshot.current.stage == "hybrid"
            assert snapshot.current.trade_date == clock.now().date()
            assert snapshot.current.preview_context is scope.preview
            assert snapshot.formal is None
        assert isinstance(deps.sealing, Sealing) and not deps.sealing.calls and not deps.sealing.close_fallback_calls
        assert isinstance(deps.settlement, Settlement) and not deps.settlement.calls
        assert status.freeze_completed_count == status.settlement_completed_count == 0
        assert status.observer.accepted_count == status.observer.completed_count == 0
        assert len(published) == 3
        assert runtime.submit_due() == 30.0
        assert runtime.wait_idle(3.0)
        assert len(market_refresh.contexts) == 1 and len(published) == 3
    finally:
        assert runtime.stop(ShutdownDeadline.start(3.0)).completed


@pytest.mark.parametrize("fail_review", (False, True))
def test_preview_waits_for_risk_review_and_reports_failure_with_local_result(fail_review: bool) -> None:
    from tests.helpers.recommendation.runtime.scheduler import SharedReviews

    started, release = threading.Event(), threading.Event()

    class BlockingReviews(SharedReviews):
        def build_hybrid(self, local, request):
            started.set()
            assert release.wait(3.0)
            if fail_review:
                raise ReviewUnavailableError("preview_review_unavailable")
            return super().build_hybrid(local, request)

    market_refresh = PreviewData()
    deps = BuildPreviewDependencies(market_refresh)
    scope = RecommendationRunScope(
        True, lambda: None, lambda: (MARKET_DATE, MARKET_DATE.replace(day=26)), deps.clock.now, lambda: "preview-a"
    )
    runtime = SchedulerRuntime(
        replace(
            deps,
            run_scope=scope,
            reviews=BlockingReviews(),
            freezes=PreviewFreezes(),
            publish_freeze=lambda _: None,
        ),
        config_version="preview-fixture",
        shutdown_timeout_seconds=2.0,
    )
    try:
        assert runtime.start()
        runtime.submit_due()
        assert started.wait(3.0)
        assert runtime.status().preview_state == "running"
        release.set()
        assert runtime.wait_idle(3.0)
        status = runtime.status()
        assert status.preview_state == ("failed" if fail_review else "ready")
        if fail_review:
            assert "preview_review_unavailable" in status.preview_error
            assert deps.index.snapshot(Strategy.TOMORROW).current.stage == "local"
        assert runtime.submit_due() == 30.0
        assert len(market_refresh.contexts) == 1
    finally:
        release.set()
        assert runtime.stop(ShutdownDeadline.start(3.0)).completed
