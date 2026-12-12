import threading


from dataclasses import replace

import pytest

from tests.helpers.recommendation.market.candidate_history_tail import NOW, HistoryInput


from trader.infra.shutdown import ShutdownDeadline

from trader.recommendation.application.ports.market_data import MarketDataPendingError
from trader.recommendation.application.ports.eligibility import CompanyExclusionsUnavailableError




from trader.recommendation.infra.market_data.published_input_preloader import PublishedInputPreloader

from tests.helpers.recommendation.runtime.published_input_preloader import (
    BuildPublishedInputCache,
)


def test_preloader_finishes_after_one_read_and_new_process_adopts_changed_identity(monkeypatch):
    source = HistoryInput(61, 1, ("600001",))
    history = BuildPublishedInputCache(source)
    ready = threading.Event()

    def initialize(cancelled):
        history.initialize(cancelled=cancelled)
        ready.set()

    preloader = PublishedInputPreloader(history, initialize=initialize)
    assert preloader.start()
    try:
        assert ready.wait(2)
        assert preloader._thread is not None
        preloader._thread.join(2)
        assert not preloader._thread.is_alive()
        before = history.entries()
        source.current = replace(source.current, snapshot_hash="b" * 64)
        with monkeypatch.context() as scope:
            scope.setattr(source, "manifest", lambda: pytest.fail("finished preloader reread disk identity"))
            scope.setattr(
                source, "iter_windows", lambda *args, **kwargs: pytest.fail("finished preloader read content")
            )
            assert not preloader.start()
            history.initialize(cancelled=lambda: False)
            assert history.cached(("600001",))
            assert history.entries() == before
        assert history.status().snapshot_hash == "a" * 64
        assert history.status().disk_snapshot_hash == "a" * 64
        assert not history.status().restart_required
        restarted = BuildPublishedInputCache(source)
        restarted.initialize(cancelled=lambda: False)
        assert restarted.status().snapshot_hash == "b" * 64
    finally:
        assert preloader.stop(wait=True, deadline=ShutdownDeadline.start(2)).completed


def test_preloader_retries_only_profiles_waiting_for_permanent_evidence():
    first = BuildPublishedInputCache(HistoryInput(61, 1, ("600001",)))
    second = BuildPublishedInputCache(HistoryInput(61, 1, ("600002",)))
    recovered = threading.Event()
    calls = []

    def load_first(cancelled):
        calls.append("first")
        if calls.count("first") == 1:
            raise CompanyExclusionsUnavailableError("company_exclusions_unavailable")
        first.initialize(cancelled=cancelled)
        recovered.set()

    def load_second(cancelled):
        calls.append("second")
        second.initialize(cancelled=cancelled)

    preloader = PublishedInputPreloader(first, initialize=load_first, observation_interval_seconds=0.01)
    preloader.register(second, load_second)
    preloader.start()
    try:
        assert recovered.wait(2)
        assert calls == ["first", "second", "first"]
        assert first.status().maintenance_state == second.status().maintenance_state == "ready"
    finally:
        assert preloader.stop(wait=True, deadline=ShutdownDeadline.start(2)).completed


def test_all_profile_inputs_precede_slow_startup_maintenance():
    first = BuildPublishedInputCache(HistoryInput(61, 1, ("600001",)))
    second = BuildPublishedInputCache(HistoryInput(61, 1, ("600002",)))
    maintenance_started, release = threading.Event(), threading.Event()
    calls = []

    def initialize(history, label, cancelled):
        history.initialize(cancelled=cancelled)
        calls.append(label)

    def maintain(_cancelled):
        maintenance_started.set()
        assert release.wait(5)

    preloader = PublishedInputPreloader(first, initialize=lambda cancelled: initialize(first, "first", cancelled))
    preloader.register_startup_observer(maintain)
    preloader.register(second, lambda cancelled: initialize(second, "second", cancelled))
    preloader.start()
    try:
        assert maintenance_started.wait(2)
        assert calls == ["first", "second"]
        assert first.status().maintenance_state == second.status().maintenance_state == "ready"
        report = preloader.stop(wait=True, deadline=ShutdownDeadline.start(0.01))
        assert not report.completed and report.timed_out
    finally:
        release.set()
        assert preloader.stop(wait=True, deadline=ShutdownDeadline.start(2)).completed


def test_startup_maintenance_failure_keeps_successful_fixed_inputs(caplog):
    history = BuildPublishedInputCache(HistoryInput(61, 1, ("600001",)))
    finished = threading.Event()
    preloader = PublishedInputPreloader(history, initialize=lambda cancelled: history.initialize(cancelled=cancelled))

    def fail(_cancelled):
        raise ValueError("private maintenance payload")

    def finish(_cancelled):
        finished.set()

    preloader.register_startup_observer(fail)
    preloader.register_startup_observer(finish)
    preloader.start()
    try:
        assert finished.wait(2)
        assert history.status().maintenance_state == "ready"
        assert history.cached(("600001",))
        assert "category=ValueError" in caplog.text
        assert "private maintenance payload" not in caplog.text
    finally:
        assert preloader.stop(wait=True, deadline=ShutdownDeadline.start(2)).completed
    with pytest.raises(RuntimeError, match="registration is closed"):
        preloader.register_startup_observer(finish)


def test_startup_maintenance_receives_stop_before_preloader_waits():
    history = BuildPublishedInputCache(HistoryInput(61, 1, ("600001",)))
    entered, finished = threading.Event(), threading.Event()

    def maintain(cancelled):
        entered.set()
        while not cancelled():
            finished.wait(0.01)
        finished.set()

    preloader = PublishedInputPreloader(history, initialize=lambda cancelled: history.initialize(cancelled=cancelled))
    preloader.register_startup_observer(maintain)
    preloader.start()
    try:
        assert entered.wait(2)
        assert preloader.stop(wait=True, deadline=ShutdownDeadline.start(1)).completed
        assert finished.is_set()
        assert history.status().maintenance_state == "ready"
    finally:
        assert preloader.stop(wait=True, deadline=ShutdownDeadline.start(2)).completed


def test_outcome_read_cancellation_reaches_the_publication_reader(monkeypatch):
    source = HistoryInput(61, 1, ("600001",))
    history = BuildPublishedInputCache(source, outcomes=source)
    history.initialize(cancelled=lambda: False)
    checks = []

    def read_windows(manifest, codes, *, sessions, check):
        checks.append(check)
        history.cancel_outcome_reads()
        check()
        pytest.fail("cancelled outcome read continued")

    monkeypatch.setattr(source, "read_windows", read_windows)
    with pytest.raises(InterruptedError, match="outcome_history_read_cancelled"):
        history.read_outcome_bars(("600001",), NOW)
    assert len(checks) == 1
    with pytest.raises(InterruptedError):
        history.read_outcome_bars(("600001",), NOW)
    assert len(checks) == 1


def test_first_preload_is_nonblocking_for_readers_and_shutdown_reports_pending_io(monkeypatch):
    source = HistoryInput(61, 1, ("600001",))
    history = BuildPublishedInputCache(source)
    entered, release = threading.Event(), threading.Event()
    windows = source.iter_windows

    def blocked(manifest, *, sessions, codes=None, check=None):
        entered.set()
        assert release.wait(5)
        yield from windows(manifest, sessions=sessions, codes=codes, check=check)

    monkeypatch.setattr(source, "iter_windows", blocked)
    preloader = PublishedInputPreloader(history, initialize=lambda cancelled: history.initialize(cancelled=cancelled))
    preloader.start()
    try:
        assert entered.wait(2)
        with pytest.raises(MarketDataPendingError, match="history_projection_loading"):
            history.load(("600001",))
        report = preloader.stop(wait=True, deadline=ShutdownDeadline.start(0.01))
        assert not report.completed and report.timed_out
    finally:
        release.set()
        assert preloader.stop(wait=True, deadline=ShutdownDeadline.start(2)).completed
    assert not history.entries()


def test_preload_rejects_changed_identity_without_retry_and_restart_adopts_new_publication(monkeypatch):
    source = HistoryInput(61, 1, ("600001",))
    history = BuildPublishedInputCache(source)
    windows = source.iter_windows
    reads = []

    def changed(manifest, *, sessions, codes=None, check=None):
        reads.append(manifest.snapshot_hash)
        yield from windows(manifest, sessions=sessions, codes=codes, check=check)
        source.current = replace(source.current, snapshot_hash="b" * 64)

    monkeypatch.setattr(source, "iter_windows", changed)
    history.initialize(cancelled=lambda: False)
    assert reads == ["a" * 64]
    assert not history.entries()
    assert history.status().maintenance_reason == "history_snapshot_changed"
    source.current = replace(source.current, snapshot_hash="c" * 64)
    monkeypatch.setattr(source, "iter_windows", windows)
    restarted = BuildPublishedInputCache(source)
    restarted.initialize(cancelled=lambda: False)
    assert restarted.status().snapshot_hash == "c" * 64
    assert not history.entries()
    assert history.status().maintenance_reason == "history_snapshot_changed"


@pytest.mark.parametrize("cancelled", (False, True))
def test_slow_preload_completes_unless_cancelled(cancelled):
    ticks = [0.0]

    class SlowHistory(HistoryInput):
        def iter_windows(self, manifest, *, sessions, codes=None, check=None):
            ticks[0] = 301.0
            yield from super().iter_windows(manifest, sessions=sessions, codes=codes, check=check)

    source = SlowHistory(61, 1, ("600001", "600002"))
    history = BuildPublishedInputCache(source, monotonic=lambda: ticks[0])
    history.initialize(cancelled=lambda: cancelled)
    if cancelled:
        assert history.entries() == {}
        assert history.status().maintenance_state == "failed"
        assert history.status().maintenance_reason == "history_preload_cancelled"
    else:
        assert set(history.entries()) == {"600001", "600002"}
        assert history.status().maintenance_state == "ready"
        assert history.status().error_count == 0


def test_preload_exceeding_old_thirty_second_limit_publishes_complete_projection():
    ticks = [0.0]

    class SlowHistory(HistoryInput):
        def iter_windows(self, manifest, *, sessions, codes=None, check=None):
            ticks[0] = 31.0
            yield from super().iter_windows(manifest, sessions=sessions, codes=codes, check=check)

    source = SlowHistory(61, 1, ("600001", "600002"))
    history = BuildPublishedInputCache(source, monotonic=lambda: ticks[0])
    history.initialize(cancelled=lambda: False)
    assert set(history.entries()) == {"600001", "600002"}
    assert history.status().maintenance_state == "ready"
    assert history.status().error_count == 0


def test_missing_outcome_history_does_not_close_online_gate():
    source = HistoryInput(61, 1, ("600001",))
    history = BuildPublishedInputCache(source)
    history.initialize(cancelled=lambda: False)
    assert history.cached(("600001",))
    assert history.read_outcome_bars(("600001",), NOW) == {}


def test_missing_short_window_does_not_hide_independent_outcomes(monkeypatch):
    short, full = HistoryInput(61, 1, ("600001",)), HistoryInput(61, 1, ("600001",))
    monkeypatch.setattr(short, "manifest", lambda: None)
    history = BuildPublishedInputCache(short, outcomes=full)
    history.initialize(cancelled=lambda: False)
    assert history.load(("600001",)) == {}
    assert len(history.read_outcome_bars(("600001",), NOW)["600001"]) == 61


def test_finished_preload_keeps_loaded_history_when_disk_becomes_unreadable(monkeypatch):
    source = HistoryInput(61, 1, ("600001",))
    history = BuildPublishedInputCache(source)
    history.initialize(cancelled=lambda: False)
    before = history.entries()

    def unavailable():
        raise RuntimeError("unreadable")

    monkeypatch.setattr(source, "manifest", unavailable)
    history.initialize(cancelled=lambda: False)
    assert history.cached(("600001",))
    assert history.entries() == before
    assert history.status().maintenance_state == "ready"
    assert history.status().error_count == 0


def test_preload_failure_is_recorded_once_and_thread_finishes():
    history = BuildPublishedInputCache(HistoryInput(61, 1, ("600001",)))
    calls = []

    def unavailable(cancelled):
        calls.append(cancelled())
        raise OSError("unreadable")

    preloader = PublishedInputPreloader(history, initialize=unavailable)
    assert preloader.start()
    try:
        assert preloader._thread is not None
        preloader._thread.join(2)
        assert not preloader._thread.is_alive()
        assert history.status().maintenance_state == "failed"
        assert history.status().maintenance_reason == "OSError"
        assert history.status().maintenance_stage == "startup_preload"
        assert not preloader.start()
        assert calls == [False]
    finally:
        assert preloader.stop(wait=True, deadline=ShutdownDeadline.start(2)).completed
