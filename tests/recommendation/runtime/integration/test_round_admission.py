from __future__ import annotations

from dataclasses import replace
from datetime import timedelta

import pytest

from tests.helpers.recommendation.publication.freeze_identity import NOW
from tests.helpers.recommendation.runtime.scheduler import RoundCleanupRuntime
from trader.infra.shutdown import ShutdownDeadline
from trader.recommendation.application.runtime.cadence import PipelineTask, ScheduledPipelineTask
from trader.recommendation.application.runtime.latest_wins import LatestWinsOffer
from trader.recommendation.application.runtime.schedule import MarketPhase
from trader.recommendation.domain.publication.models import Strategy

pytestmark = [pytest.mark.slow_runtime]


@pytest.mark.parametrize("offer", [LatestWinsOffer.COALESCED, LatestWinsOffer.STALE, LatestWinsOffer.REJECTED])
def test_unqueued_wave_releases_round_admission(monkeypatch, offer) -> None:
    runtime = RoundCleanupRuntime()
    scheduled = ScheduledPipelineTask(PipelineTask.SCORE, NOW, MarketPhase.BEFORE_CLOSE)
    monkeypatch.setattr(runtime._score_lane, "offer", lambda _item: offer)
    assert not runtime._submit_round_tasks((scheduled,), scheduled)
    following = runtime._dependencies.rounds.enter(runtime._dependencies.round_profile, (scheduled,))
    assert following is not None
    runtime._dependencies.rounds.finish(runtime._dependencies.round_profile, following.sequence)


@pytest.mark.parametrize("rejected_offer", (LatestWinsOffer.COALESCED, LatestWinsOffer.STALE, LatestWinsOffer.REJECTED))
def test_unqueued_wave_preserves_deferred_tasks_before_another_auxiliary_admission(monkeypatch, rejected_offer):
    runtime = RoundCleanupRuntime()
    submitted = []
    offers = iter((LatestWinsOffer.ACCEPTED, rejected_offer, LatestWinsOffer.ACCEPTED))
    monkeypatch.setattr(runtime._score_lane, "offer", lambda task: submitted.append(task) or next(offers))
    lease = runtime._session.capture()
    auxiliary = ScheduledPipelineTask(PipelineTask.INTRADAY_TAIL, NOW, MarketPhase.BEFORE_CLOSE, session=lease)
    scheduled = replace(auxiliary, task=PipelineTask.SCORE)
    profile = runtime._dependencies.round_profile
    rounds = runtime._dependencies.rounds
    assert runtime._submit_round_tasks((auxiliary,), scheduled)
    first = submitted[-1]
    assert not runtime._submit_round_tasks((replace(auxiliary, task=PipelineTask.FULL_MARKET),), scheduled)
    rounds.finish(profile, first.round_sequence)
    assert not runtime._submit_round_tasks((auxiliary,), scheduled)
    assert {task.task for task in submitted[-1].round_tasks} == {PipelineTask.FULL_MARKET, PipelineTask.INTRADAY_TAIL}
    assert runtime._submit_round_tasks((auxiliary,), scheduled)
    following = submitted[-1]
    try:
        assert {task.task for task in following.round_tasks} == {PipelineTask.FULL_MARKET, PipelineTask.INTRADAY_TAIL}
    finally:
        rounds.finish(profile, following.round_sequence)
        rounds.withdraw(profile)


@pytest.mark.parametrize("rotate_session", (False, True))
def test_deferred_round_tasks_use_the_scheduler_session_without_crossing_rotation(monkeypatch, rotate_session):
    runtime = RoundCleanupRuntime()
    submitted = []
    monkeypatch.setattr(runtime, "_submit_scoring", lambda task: submitted.append(task) or True)
    lease = runtime._session.capture()
    auxiliary = ScheduledPipelineTask(PipelineTask.INTRADAY_TAIL, NOW, MarketPhase.BEFORE_CLOSE)
    scheduled = replace(auxiliary, task=PipelineTask.SCORE, session=lease)
    assert runtime._submit_round_tasks((auxiliary,), scheduled)
    first = submitted[-1]
    market = replace(auxiliary, task=PipelineTask.FULL_MARKET)
    assert not runtime._submit_round_tasks((market,), scheduled)
    profile = runtime._dependencies.round_profile
    rounds = runtime._dependencies.rounds
    rounds.finish(profile, first.round_sequence)
    if rotate_session:
        runtime._dependencies.clock.current -= timedelta(seconds=1)
    lease = runtime._session.capture()
    current = replace(scheduled, scheduled_at=runtime._dependencies.clock.now(), session=lease)
    auxiliary = replace(auxiliary, scheduled_at=current.scheduled_at)
    assert runtime._submit_round_tasks((auxiliary,), current)
    following = submitted[-1]
    try:
        assert {task.task for task in following.round_tasks} == (
            {PipelineTask.INTRADAY_TAIL} if rotate_session
            else {PipelineTask.FULL_MARKET, PipelineTask.INTRADAY_TAIL}
        )
        assert all(task.session == lease for task in following.round_tasks)
        # Subtraction can lose precision across a power-of-two boundary on the monotonic clock.
        assert following.round_deadline_monotonic == following.round_started_monotonic + 180.0
    finally:
        rounds.finish(profile, following.round_sequence)
        rounds.withdraw(profile)


def test_round_refreshes_candidates_after_auxiliary_inputs_before_scoring(monkeypatch) -> None:
    runtime = RoundCleanupRuntime()
    tasks = tuple(
        ScheduledPipelineTask(task, NOW, MarketPhase.BEFORE_CLOSE)
        for task in (PipelineTask.FULL_MARKET, PipelineTask.CANDIDATE_QUOTES, PipelineTask.INTRADAY_TAIL, PipelineTask.INDUSTRY_HEAT)
    )
    rounds = runtime._dependencies.rounds
    profile = runtime._dependencies.round_profile
    admission = rounds.enter(profile, tasks)
    assert admission is not None
    executed = []

    def execute(task):
        executed.append(task.task)
        return True

    monkeypatch.setattr(runtime, "_execute_pipeline_task", execute)
    monkeypatch.setattr(
        runtime,
        "_execute_score_pair",
        lambda _task, **_kwargs: executed.append(PipelineTask.SCORE),
    )
    runtime._process_recommendation_round(replace(tasks[0], round_sequence=admission.sequence, round_tasks=tasks))
    assert set(executed[:-2]) == {PipelineTask.FULL_MARKET, PipelineTask.INTRADAY_TAIL, PipelineTask.INDUSTRY_HEAT}
    assert executed[-2:] == [PipelineTask.CANDIDATE_QUOTES, PipelineTask.SCORE]
    following = rounds.enter(profile, tasks)
    assert following is not None and following.sequence != admission.sequence
    rounds.finish(profile, following.sequence)


@pytest.mark.parametrize(("hour", "minute_changed", "expected"), (
    (14, True, (PipelineTask.INTRADAY_TAIL, PipelineTask.CANDIDATE_QUOTES, PipelineTask.SCORE)),
    (14, False, (PipelineTask.INTRADAY_TAIL,)),
    (12, True, (PipelineTask.INTRADAY_TAIL, PipelineTask.SCORE)),
    (15, True, ()),
))
def test_isolated_intraday_task_refreshes_candidates_for_changed_live_inputs(monkeypatch, hour, minute_changed, expected):
    runtime = RoundCleanupRuntime()
    at = NOW.replace(hour=hour, minute=0)
    runtime._dependencies.clock.current = at
    task = ScheduledPipelineTask(PipelineTask.INTRADAY_TAIL, at, MarketPhase.BEFORE_CLOSE)
    rounds = runtime._dependencies.rounds
    admission = rounds.enter(runtime._dependencies.round_profile, (task,))
    assert admission is not None
    executed = []

    def execute(request):
        executed.append(request.task)
        return minute_changed if request.task is PipelineTask.INTRADAY_TAIL else False

    monkeypatch.setattr(runtime, "_execute_pipeline_task", execute)
    monkeypatch.setattr(runtime, "_execute_score_pair", lambda *_a, **_kw: executed.append(PipelineTask.SCORE))
    runtime._process_recommendation_round(replace(task, round_sequence=admission.sequence, round_tasks=(task,)))
    assert tuple(executed) == expected


@pytest.mark.parametrize("outcome,reported", (
    ("cancelled", False), ("waiting_inputs", False), ("publication_window_closed", False), ("timeout", True),
))
def test_round_collection_reports_only_an_actual_deadline_timeout(monkeypatch, outcome, reported):
    runtime = RoundCleanupRuntime()
    rounds = runtime._dependencies.rounds
    profile = runtime._dependencies.round_profile
    scheduled = ScheduledPipelineTask(PipelineTask.SCORE, NOW, MarketPhase.BEFORE_CLOSE)
    admission = rounds.enter(profile, (scheduled,))
    assert admission is not None
    status = replace(rounds.status(), outcome=outcome)
    monkeypatch.setattr(rounds, "prepared", lambda *_args: None)
    monkeypatch.setattr(rounds, "status", lambda: status)
    try:
        runtime._execute_recommendation_round(replace(scheduled, round_sequence=admission.sequence))
        assert runtime.status().refresh_failure_count == int(reported)
    finally:
        rounds.finish(profile, admission.sequence)
        runtime.stop(ShutdownDeadline.start(2.0))


def test_round_rechecks_close_after_preparing_initial_quotes(monkeypatch):
    runtime = RoundCleanupRuntime()
    dependencies = runtime._dependencies
    at = NOW.replace(hour=14, minute=59, second=59)
    dependencies.clock.current = at
    initial_overlay = dependencies.freezes.initial_overlay

    def advance_during_projection(identity):
        overlay = initial_overlay(identity)
        dependencies.clock.current = at.replace(hour=15, minute=0, second=0)
        return overlay

    monkeypatch.setattr(dependencies.freezes, "initial_overlay", advance_during_projection)
    requests = tuple(runtime._scheduled_request(strategy, at, "before_close") for strategy in (
        Strategy.TOMORROW, Strategy.D25,
    ))
    admission = dependencies.rounds.enter(dependencies.round_profile, (
        ScheduledPipelineTask(PipelineTask.SCORE, at, MarketPhase.BEFORE_CLOSE),
    ))
    runtime.start()
    try:
        runtime._cycles.execute_round_pair(requests, round_sequence=admission.sequence)
        assert all(dependencies.index.snapshot(request.strategy).current is None for request in requests)
        assert dependencies.rounds.status().outcome == "publication_window_closed"
        assert runtime.status().publish_rejection_count == 2
        assert runtime.status().last_error_code == ""
        assert dependencies.market_refresh.released_requests == list(requests)
    finally:
        dependencies.rounds.finish(dependencies.round_profile, admission.sequence)
        runtime.stop(ShutdownDeadline.start(2.0))


@pytest.mark.parametrize("accepted_round", (False, True))
def test_only_a_complete_round_recovers_its_global_collection_timeout(monkeypatch, accepted_round):
    runtime = RoundCleanupRuntime()
    dependencies = runtime._dependencies
    now = [0.0]
    monkeypatch.setattr(dependencies.rounds, "_monotonic", lambda: now[0])
    task = ScheduledPipelineTask(PipelineTask.SCORE, NOW, MarketPhase.BEFORE_CLOSE)
    profile = dependencies.round_profile
    expired = dependencies.rounds.enter(profile, (task,))
    assert expired is not None
    now[0] = 181.0
    assert not dependencies.rounds.collected(profile, expired.sequence)
    runtime._record_collection_failure(expired.sequence)
    dependencies.rounds.finish(profile, expired.sequence)
    runtime._record_failure("refresh", "unrelated_pending")
    requests = tuple(runtime._scheduled_request(strategy, NOW, "before_close") for strategy in (
        Strategy.TOMORROW, Strategy.D25,
    ))
    following = dependencies.rounds.enter(profile, (task,)) if accepted_round else None
    runtime.start()
    try:
        if accepted_round:
            assert following is not None
            now[0] = following.started_monotonic + 179.0
            runtime._cycles.execute_round_pair(requests, round_sequence=following.sequence)
            assert dependencies.rounds.status().outcome == "published"
        else:
            for request in requests:
                runtime._cycles.execute(request)
        status = runtime.status()
        assert status.local_publish_count == 2
        issues = {issue.code: issue for issue in status.recent_errors}
        assert issues["refresh:round_collection_timeout"].recovery_status == (
            "recovered" if accepted_round else "active"
        )
        assert issues["refresh:unrelated_pending"].recovery_status == "active"
        assert status.refresh_failure_count == 2
    finally:
        if following is not None:
            dependencies.rounds.finish(profile, following.sequence)
        runtime.stop(ShutdownDeadline.start(2.0))
