"""New publications signal restart without replacing startup inputs or doing query I/O."""

import sqlite3
import threading
import time
from dataclasses import replace
from datetime import timedelta

import pytest

from tests.helpers.download.company.company_startup import _AT, _DATES, _snapshot
from tests.helpers.download.company_resources import SQLiteCompanyEvidenceReaderFixture, SQLiteCompanyFactsIndexFixture
from tests.helpers.download.configuration import CompanyEventPolicyFixture
from tests.helpers.recommendation.company_research import PublishedCompanyResearchFixture
from tests.helpers.recommendation.market.candidate_history_tail import HistoryInput, NOW
from tests.helpers.recommendation.runtime.official_static_population import BuildStaticPopulationFixture
from tests.helpers.recommendation.runtime.published_input_preloader import BuildPublishedInputCache
from tests.helpers.shared.configuration import SqlitePolicyFixture
from tests.helpers.shared.reference_fixtures import PreparedFixture
from trader.download.domain.company_facts import CompileCompanyFacts
from trader.download.infra.reference_index import SQLiteReferenceIndex
from trader.download.infra.company_facts_index import ReadCompanyPublicationIdentity
from trader.infra.shutdown import ShutdownDeadline
from trader.infra.sqlite_connection import SqliteConnectionOptions, SqliteSession
from trader.recommendation.application.pipeline.static_market.static_market_cache import StaticMarketCache
from trader.recommendation.application.pipeline.static_market.static_pipeline import StaticMarketPipeline
from trader.recommendation.application.runtime.run_scope import RecommendationRunScope
from trader.recommendation.infra.market_data.published_input_preloader import PublishedInputPreloader
from trader.recommendation.infra.market_data.published_references import PublishedReferences, ReferencePreloadError
from trader.recommendation.infra.market_data.trading_calendar import ChinaTradingCalendar


class _ObservableHistory(HistoryInput):
    def publication_identity(self, *, cancel_requested=None):
        if cancel_requested is not None and cancel_requested():
            raise InterruptedError("history_observation_cancelled")
        return self.current.snapshot_hash


def test_history_observation_preserves_loaded_projection_and_reports_recovery(monkeypatch):
    source = _ObservableHistory(61, 1, ("600001",))
    history = BuildPublishedInputCache(source)
    history.initialize(cancelled=lambda: False)
    before = history.entries()
    source.current = replace(source.current, snapshot_hash="b" * 64)
    monkeypatch.setattr(source, "manifest", lambda: pytest.fail("observation loaded history manifest"))
    monkeypatch.setattr(source, "iter_windows", lambda *args, **kwargs: pytest.fail("observation scanned prices"))
    history.observe_publication(lambda: False)
    assert history.status().snapshot_hash == "a" * 64
    assert history.status().disk_snapshot_hash == "b" * 64
    assert history.status().restart_required
    assert history.entries() == before

    def unavailable(**kwargs):
        raise RuntimeError("unreadable")

    with monkeypatch.context() as scope:
        scope.setattr(source, "publication_identity", unavailable)
        history.observe_publication(lambda: False)
    assert history.status().disk_snapshot_hash == "b" * 64
    assert history.status().publication_observation_failure == "history_observation:RuntimeError"
    history.observe_publication(lambda: True)
    assert history.status().publication_observation_failure is not None
    history.observe_publication(lambda: False)
    assert history.status().publication_observation_failure is None


def test_reference_observation_uses_real_pointer_and_status_does_no_io(tmp_path, monkeypatch):
    index = SQLiteReferenceIndex(tmp_path / "reference.sqlite3", sqlite_policy=SqlitePolicyFixture())
    first = PreparedFixture(NOW)
    index.publish(first, first.st_evidence)
    references = PublishedReferences(index.read, index.identity, lambda _at: (), max_age_seconds=3600)
    references.initialize()
    second = PreparedFixture(NOW, tuple(replace(item, name="最新公司名称") for item in first.official_universe))
    index.publish(second, second.st_evidence)
    monkeypatch.setattr(references, "_read", lambda: pytest.fail("observer loaded reference payload"))
    references.observe_publication(lambda: False)
    assert references.reference() is not None and references.reference().identity == first.identity
    status = references.status()
    assert status.loaded_identity == first.identity and status.disk_identity == second.identity
    assert status.restart_required and status.publication_observation_failure is None
    monkeypatch.setattr(references, "_read_identity", lambda **kwargs: pytest.fail("status did I/O"))
    assert references.status() == status
    references.observe_publication(lambda: True)


def test_shared_reference_retries_once_before_static_and_history_binding():
    reference = PreparedFixture(NOW)
    tick, reads = [0.0], []

    def read():
        reads.append(tick[0])
        if len(reads) == 1:
            raise OSError("temporary read failure")
        return reference

    references = PublishedReferences(
        read, lambda: reference.identity, lambda _: (), max_age_seconds=3600, monotonic=lambda: tick[0],
    )
    calendar = ChinaTradingCalendar(references.reference, now=lambda: NOW)
    scope = RecommendationRunScope(True, references.initialize, calendar.open_dates, lambda: NOW, lambda: "preview")
    scope.initialize()
    assert not scope.resolved
    history = BuildPublishedInputCache(HistoryInput(62, 0, ("600001",)))
    _, _, _, service = BuildStaticPopulationFixture(published_references=references, published_history=history)
    service._static_pipeline = StaticMarketPipeline(
        service.eligibility, cache=StaticMarketCache(), monotonic=lambda: tick[0],
        historical_st_eligibility=references.historical_st_eligibility,
    )
    waiting, ready = threading.Event(), threading.Event()

    def initialize(cancelled):
        service.initialize_published_inputs(cancelled, model_version="fixture", config_version="fixture")
        ready.set()

    preloader = PublishedInputPreloader(history, initialize=initialize, observation_interval_seconds=0.01)
    preloader.register_startup_observer(lambda _: waiting.set())
    preloader.start()
    try:
        assert waiting.wait(2)
        assert history.status().maintenance_reason == "reference_OSError"
        assert not history.entries() and history.status().snapshot_hash is None
        tick[0] = 29.99
        for _ in range(4):
            scope.initialize()
        assert not scope.resolved and reads == [0.0]
        tick[0] = 30
        scope.initialize()
        assert ready.wait(2)
        assert scope.resolved and not scope.is_preview and reads == [0.0, 30]
        assert set(history.entries()) == {"600001"}
        assert history.status().maintenance_state == "ready"
    finally:
        assert preloader.stop(wait=True, deadline=ShutdownDeadline.start(2)).completed


def test_busy_pointer_read_shares_retry_deadline_with_observation_and_preload():
    reference = PreparedFixture(NOW)
    tick, attempts = [0.0], []

    def identity(*, cancel_requested=None):
        attempts.append(tick[0])
        if len(attempts) <= 2:
            raise ValueError("reference_database_unavailable") from sqlite3.OperationalError("database is locked")
        return reference.identity

    references = PublishedReferences(
        lambda: reference, identity, lambda _: (), max_age_seconds=3600, monotonic=lambda: tick[0],
    )
    for elapsed in (0, 29, 30, 59):
        tick[0] = elapsed
        with pytest.raises(ReferencePreloadError) as failure:
            references.require_for_preload()
        assert failure.value.retryable
        references.observe_publication(lambda: False)
    assert attempts == [0, 30]
    tick[0] = 60
    references.require_for_preload()
    assert references.reference() is reference


def test_locked_reference_cannot_adopt_new_publication_during_delayed_retry():
    first = PreparedFixture(NOW)
    current = [first]
    tick, reads = [0.0], []

    def read():
        reads.append(current[0].identity)
        if len(reads) == 1:
            raise ValueError("reference_database_unavailable") from sqlite3.OperationalError("database is locked")
        return current[0]

    references = PublishedReferences(
        read, lambda: current[0].identity, lambda _: (), max_age_seconds=3600, monotonic=lambda: tick[0],
    )
    with pytest.raises(ReferencePreloadError) as failure:
        references.require_for_preload()
    assert failure.value.retryable
    current[0] = PreparedFixture(NOW + timedelta(days=1))
    tick[0] = 30
    with pytest.raises(ReferencePreloadError, match="reference_publication_changed") as changed:
        references.require_for_preload()
    assert not changed.value.retryable
    tick[0] = 90
    references.initialize()
    assert references.reference() is None and reads == [first.identity]
    assert references.status().restart_required


@pytest.mark.parametrize("failure", [None, PermissionError(), ValueError("damaged"), sqlite3.DatabaseError("corrupt")])
def test_hard_reference_failure_is_not_retried(failure):
    tick, reads = [0.0], []

    def read():
        reads.append(tick[0])
        if failure is not None:
            raise failure
        return None

    references = PublishedReferences(
        read, lambda: "fixture", lambda _: (), max_age_seconds=3600, monotonic=lambda: tick[0],
    )
    references.initialize()
    tick[0] = 60
    with pytest.raises(ReferencePreloadError) as error:
        references.require_for_preload()
    assert not error.value.retryable and reads == [0.0]


def test_reference_capacity_failure_never_publishes_partial_inputs():
    reference = PreparedFixture(NOW)
    references = PublishedReferences(
        lambda: reference,
        lambda: reference.identity,
        lambda _: (),
        max_age_seconds=3600,
        reserve_bytes=lambda _: False,
    )
    with pytest.raises(ReferencePreloadError, match="reference_preload_capacity") as failure:
        references.require_for_preload()
    assert not failure.value.retryable
    assert references.reference() is None and references.static_reference().reference is None


def test_company_observation_sees_new_commit_without_replacing_loaded_facts(tmp_path, monkeypatch):
    writer = SQLiteCompanyFactsIndexFixture(tmp_path / "company.sqlite3")
    writer.initialize()
    facts = CompileCompanyFacts(_snapshot(), CompanyEventPolicyFixture())
    sources = {"investigation": "cninfo"}
    writer.publish((facts,), sources, None, _AT)
    reader = SQLiteCompanyEvidenceReaderFixture(writer.path)
    research = PublishedCompanyResearchFixture(
        reader, wall_clock=lambda: _AT, open_dates=lambda: _DATES, monotonic=time.monotonic,
    )
    research.initialize((facts.code,), cancelled=lambda: False)
    before = research.cached((facts.code,), include_structured=True, as_of=_AT)
    first_identity = research.status().loaded_identity
    with SqliteSession(writer.path, SqliteConnectionOptions(read_only=True), sqlite_policy=SqlitePolicyFixture()) as connection:
        parent = ReadCompanyPublicationIdentity(connection)
    writer.publish((replace(facts, checked_at=_AT + timedelta(seconds=1), published_at=_AT + timedelta(seconds=1)),), sources, parent, _AT + timedelta(seconds=1))
    monkeypatch.setattr(reader, "visit", lambda *args, **kwargs: pytest.fail("observer reloaded company facts"))
    monkeypatch.setattr(reader, "publication_version", lambda: pytest.fail("observer verified all company facts"))
    research.observe_publication(lambda: False)
    status = research.status()
    assert status.restart_required and status.loaded_identity == first_identity
    assert status.disk_identity != first_identity and status.publication_observation_failure is None
    assert research.cached((facts.code,), include_structured=True, as_of=_AT) == before
    monkeypatch.setattr(reader, "publication_identity", lambda **kwargs: pytest.fail("status did I/O"))
    assert research.status() == status
    research.observe_publication(lambda: True)


def test_owned_worker_observes_after_preload_and_stops_in_same_deadline():
    history = BuildPublishedInputCache(_ObservableHistory(61, 1, ("600001",)))
    ready, observed = threading.Event(), threading.Event()
    order = []

    def initialize(cancelled):
        history.initialize(cancelled=cancelled)
        order.append("preloaded")
        ready.set()

    def observe(cancelled):
        order.append("observed")
        observed.set()

    preloader = PublishedInputPreloader(history, initialize=initialize, observation_interval_seconds=0.01)
    preloader.register_publication_observer(observe)
    assert preloader.start()
    try:
        assert ready.wait(2) and observed.wait(2)
        assert order[0] == "preloaded" and "observed" in order[1:]
        with pytest.raises(RuntimeError, match="registration is closed"):
            preloader.register_publication_observer(observe)
    finally:
        assert preloader.stop(wait=True, deadline=ShutdownDeadline.start(2)).completed
    assert not preloader.start()


def test_cancellation_during_observation_discards_late_identity(monkeypatch):
    source = _ObservableHistory(61, 1, ("600001",))
    history = BuildPublishedInputCache(source)
    history.initialize(cancelled=lambda: False)
    cancelled = threading.Event()

    def late_identity(**kwargs):
        cancelled.set()
        return "b" * 64

    monkeypatch.setattr(source, "publication_identity", late_identity)
    history.observe_publication(cancelled.is_set)
    assert history.status().disk_snapshot_hash == "a" * 64
    assert not history.status().restart_required
