import sqlite3
import threading
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import date, timedelta

import pytest

from tests.helpers.recommendation.market.candidate_history_tail import CALENDAR, NOW, HistoryInput
from tests.helpers.recommendation.publication.shared_history_projection import (
    BuildHistoryProjectionCache,
)
from trader.download.application.read_published_history import ReadPublishedHistoryUseCase
from trader.download.domain.published_history import (
    PublishedHistoryCell,
    PublishedHistoryManifest,
    PublishedHistoryWindow,
)
from trader.infra.settings.models import HistoryPreloadSettings
from trader.infra.shutdown import ShutdownDeadline
from trader.recommendation.application.ports.market_data import MarketDataPendingError, MarketDataUnavailableError
from trader.recommendation.domain.outcomes.models import OutcomeTarget
from trader.recommendation.domain.publication.models import Strategy
from trader.recommendation.infra.market_data.published_history_cache import PublishedHistoryCache
from trader.recommendation.infra.market_data.published_input_preloader import PublishedInputPreloader
from trader.recommendation.infra.market_data.shared_history_projection import SharedHistoryProjection
from trader.recommendation.infra.performance.history_context_reuse import ReusableHistoryContexts


@pytest.mark.parametrize("reuse", (False, True))
def test_shared_scan_matches_independent_profile_projections_and_reuses_retained_bars(reuse):
    source = HistoryInput(252, 0, ("600001", "600002"))
    reservations = []
    candidate = ReusableHistoryContexts() if reuse else None
    owner = SharedHistoryProjection(
        ReadPublishedHistoryUseCase(source),
        monotonic=lambda: 0.0,
        reserve_bytes=lambda size: reservations.append(size) or True,
        settings=HistoryPreloadSettings(warn_after_seconds=300.0),
        context_builder=candidate.build if candidate is not None else None,
    )
    contracts = ((251, True, False), (36, False, False), (61, False, False), (61, False, True))
    shared = tuple(BuildHistoryProjectionCache(source, sessions, owner, rank, sequence) for sessions, rank, sequence in contracts)
    shared[0].initialize(cancelled=lambda: False)
    for profile, (sessions, rank, sequence) in zip(shared, contracts, strict=True):
        reference = BuildHistoryProjectionCache(source, sessions, rank=rank, sequence=sequence)
        reference.initialize(cancelled=lambda: False)
        assert profile.entries() == reference.entries()
        assert profile.completed_model_inputs(source.current.universe_codes, NOW) == reference.completed_model_inputs(
            source.current.universe_codes, NOW
        )
        profile.initialize(cancelled=lambda: False)
        assert profile.status().history_scan_count == 1
    assert owner.scan_count == 1 and owner.window_count == 2
    assert len(reservations) == 1 and reservations[0] > 0
    assert shared[0].entries()["600001"].bars is shared[-1].entries()["600001"].bars
    for code in source.current.universe_codes:
        contexts = tuple(profile.entries()[code].context for profile in shared)
        assert contexts[0] is not contexts[1]
        assert contexts[1] is contexts[2] is contexts[3]
        assert tuple(context.sample_count for context in contexts) == (251, 61, 61, 61)
    if candidate is not None:
        assert candidate.counts.hits > 0 and candidate.counts.entries <= 2
        candidate.clear()
        assert candidate.counts.entries == 0


def test_batch_model_quality_reads_calendar_once_and_keeps_date_failures():
    source = HistoryInput(252, 0, ("600001", "600002"))
    calls = []

    def calendar():
        calls.append(True)
        return CALENDAR

    cache = BuildHistoryProjectionCache(source, 251, rank=True, calendar=calendar)
    cache.initialize(cancelled=lambda: False)
    calls.clear()
    inputs = cache.completed_model_inputs(source.current.universe_codes, NOW)
    assert len(calls) == 1 and all(item.quality.failure is None for item in inputs)
    future = cache.completed_model_inputs(("600001",), NOW.replace(year=2027))[0]
    assert future.quality.failure == "history_model_date_mismatch"


def test_missing_history_does_not_require_a_ready_calendar_for_quality_projection():
    source = HistoryInput(252, 0, ("600001",))

    def unavailable_calendar():
        raise AssertionError("unavailable history must not read calendar")

    cache = BuildHistoryProjectionCache(source, 251, calendar=unavailable_calendar)
    assert cache.completed_model_inputs(("600001",), NOW)[0].quality.failure == "history_snapshot_unavailable"


def test_cancelled_shared_preload_publishes_no_partial_profile():
    source = HistoryInput(252, 0, ("600001", "600002"))
    owner = SharedHistoryProjection(ReadPublishedHistoryUseCase(source), monotonic=lambda: 0.0, settings=HistoryPreloadSettings(warn_after_seconds=300.0))
    first, second = BuildHistoryProjectionCache(source, 251, owner), BuildHistoryProjectionCache(source, 61, owner)
    first.initialize(cancelled=lambda: True)
    assert first.entries() == second.entries() == {}
    assert first.status().maintenance_reason == "history_preload_cancelled"
    with pytest.raises(RuntimeError, match="registration is closed"):
        BuildHistoryProjectionCache(source, 61, owner)


@pytest.mark.parametrize("slow_phase", ("reading", "publishing"))
def test_slow_preload_warns_once_and_finishes_without_rescanning(slow_phase, caplog):
    ticks = [0.0]

    class SlowHistory(HistoryInput):
        def iter_windows(self, manifest, *, sessions, codes=None, check=None):
            if slow_phase == "reading":
                ticks[0] = 301.0
            assert check is not None
            check()
            yield from super().iter_windows(manifest, sessions=sessions, codes=codes, check=check)
            ticks[0] = 602.0 if slow_phase == "reading" else 0.0

    def reserve_shared(_size):
        ticks[0] = 903.0
        return True

    source = SlowHistory(252, 0, ("600001",))
    history = ReadPublishedHistoryUseCase(source)
    owner = SharedHistoryProjection(
        history, monotonic=lambda: ticks[0], settings=HistoryPreloadSettings(warn_after_seconds=300.0),
        reserve_bytes=reserve_shared,
    )
    cache = PublishedHistoryCache(
        history, lookback_sessions=251, projection_owner=owner, monotonic=lambda: ticks[0]
    )
    cache.record_maintenance("loading", stage="reading_published_snapshot")
    with pytest.raises(MarketDataPendingError):
        cache.require_projection()
    cache.initialize(cancelled=lambda: False)
    cache.require_projection()
    assert len(cache.entries()) == 1 and owner.window_count == 1 and owner.scan_count == 1
    assert cache.status().maintenance_reason is None
    assert cache.status().maintenance_total_units == 1
    messages = [record.getMessage() for record in caplog.records if "继续读取" in record.getMessage()]
    assert len(messages) == 1
    assert ("301.000" if slow_phase == "reading" else "903.000") in messages[0]
    cache.initialize(cancelled=lambda: False)
    assert owner.scan_count == 1


def test_manifest_change_fails_without_rescanning_or_mixing_profiles():
    class History(HistoryInput):
        def manifest(self):
            self.calls = getattr(self, "calls", 0) + 1
            if self.calls == 2:
                self.current = replace(self.current, snapshot_hash="b" * 64)
            return self.current

    source = History(252, 0, ("600001",))
    owner = SharedHistoryProjection(ReadPublishedHistoryUseCase(source), monotonic=lambda: 0.0, settings=HistoryPreloadSettings(warn_after_seconds=300.0))
    first, second = BuildHistoryProjectionCache(source, 251, owner), BuildHistoryProjectionCache(source, 61, owner)
    first.initialize(cancelled=lambda: False)
    assert not first.entries() and not second.entries()
    assert first.status().maintenance_reason == second.status().maintenance_reason == "history_snapshot_changed"
    assert owner.scan_count == 1


@pytest.mark.parametrize("failure", (OSError, ValueError, sqlite3.OperationalError, RuntimeError))
def test_preload_errors_are_reported_without_retrying_for_any_profile(failure):
    class TransientHistory(HistoryInput):
        attempts = 0

        def iter_windows(self, manifest, *, sessions, codes=None, check=None):
            self.attempts += 1
            raise failure("invalid_history")

    source = TransientHistory(252, 0, ("600001",))
    owner = SharedHistoryProjection(
        ReadPublishedHistoryUseCase(source), monotonic=lambda: 0.0,
        settings=HistoryPreloadSettings(warn_after_seconds=10),
    )
    first, second = BuildHistoryProjectionCache(source, 251, owner), BuildHistoryProjectionCache(source, 61, owner)
    first.initialize(cancelled=lambda: False)
    second.initialize(cancelled=lambda: False)
    assert source.attempts == 1
    assert not first.entries() and not second.entries()
    assert first.status().maintenance_reason == second.status().maintenance_reason == failure.__name__


@pytest.mark.parametrize("cause,expected", (
    ("sqlite_publication_checksum_mismatch", "sqlite_publication_checksum_mismatch"),
    ("sqlite_publication_file_missing", "sqlite_publication_file_missing"),
    ("history_snapshot_partition_invalid", "history_snapshot_partition_invalid"),
    ("private_supplier_payload", "RuntimeError"),
))
def test_preload_retains_only_declared_failure_codes_from_the_cause_chain(cause, expected, caplog):
    class FailedHistory(HistoryInput):
        def iter_windows(self, manifest, *, sessions, codes=None, check=None):
            try:
                raise ValueError(cause)
            except ValueError as exc:
                raise RuntimeError("history_control_invalid" if expected != "RuntimeError" else "private_wrapper") from exc

    source = FailedHistory(252, 0, ("600001",))
    owner = SharedHistoryProjection(
        ReadPublishedHistoryUseCase(source), monotonic=lambda: 0.0,
        settings=HistoryPreloadSettings(warn_after_seconds=10),
    )
    first, second = BuildHistoryProjectionCache(source, 251, owner), BuildHistoryProjectionCache(source, 61, owner)
    first.initialize(cancelled=lambda: False)
    second.initialize(cancelled=lambda: False)

    assert first.status().maintenance_reason == second.status().maintenance_reason == expected
    assert expected in caplog.text
    assert "private_supplier_payload" not in caplog.text and "private_wrapper" not in caplog.text
    assert sum("历史预读失败" in item.getMessage() for item in caplog.records) == 1


def test_cancellation_after_warning_still_stops_without_partial_projection(caplog):
    ticks = [0.0]
    cancelled = [False]

    class SlowHistory(HistoryInput):
        def iter_windows(self, manifest, *, sessions, codes=None, check=None):
            ticks[0] = 4
            assert check is not None
            check()
            cancelled[0] = True
            yield from super().iter_windows(manifest, sessions=sessions, codes=codes, check=check)

    source = SlowHistory(252, 0, ("600001",))
    owner = SharedHistoryProjection(
        ReadPublishedHistoryUseCase(source), monotonic=lambda: ticks[0],
        settings=HistoryPreloadSettings(warn_after_seconds=3),
    )
    first, second = BuildHistoryProjectionCache(source, 251, owner), BuildHistoryProjectionCache(source, 61, owner)
    first.initialize(cancelled=lambda: cancelled[0])
    assert owner.scan_count == 1
    assert not first.entries() and not second.entries()
    assert first.status().maintenance_reason == second.status().maintenance_reason == "history_preload_cancelled"
    assert "4.000 秒" in caplog.text and "继续读取" in caplog.text


def test_filtered_preload_cancellation_closes_iterator_and_does_not_publish_partial_profiles():
    cancelled = [False]

    class History(HistoryInput):
        closed = False

        def iter_windows(self, manifest, *, sessions, codes=None, check=None):
            try:
                for window in super().iter_windows(manifest, sessions=sessions, codes=codes, check=check):
                    cancelled[0] = True
                    yield window
            finally:
                self.closed = True

    source = History(252, 0, ("600001", "600002"))
    owner = SharedHistoryProjection(ReadPublishedHistoryUseCase(source), monotonic=lambda: 0.0, settings=HistoryPreloadSettings(warn_after_seconds=300))
    profiles = tuple(BuildHistoryProjectionCache(source, sessions, owner) for sessions in (251, 251, 61, 61))
    codes = frozenset({"600001"})
    profiles[0].initialize(cancelled=lambda: cancelled[0], codes=codes)
    assert source.closed and owner.scan_count == 1
    assert all(not profile.entries() and profile.status().maintenance_reason == "history_preload_cancelled" for profile in profiles)
    profiles[-1].initialize(cancelled=lambda: False, codes=codes)
    assert owner.scan_count == 1
    with pytest.raises(RuntimeError, match="history_projection_eligibility_changed"):
        profiles[0].initialize(cancelled=lambda: False, codes=frozenset({"600002"}))


def test_seed_extension_stops_when_the_original_history_window_is_complete():
    class History(HistoryInput):
        def __init__(self):
            super().__init__(62, 0, ("600001",))
            dates = tuple(
                day
                for offset in reversed(range(2800))
                if (day := self.current.data_cutoff - timedelta(days=offset)).weekday() < 5
            )
            self.current = replace(self.current, calendar_dates=dates)
            self.seed_day = dates[-150]
            self.resume_day = dates[-10]
            self.requested_dates = []

        def window(self, code, dates):
            complete = super().window(code, dates)
            return PublishedHistoryWindow(
                code,
                tuple(
                    cell
                    if cell.trade_date == self.seed_day or cell.trade_date >= self.resume_day
                    else PublishedHistoryCell(code, cell.trade_date, "tencent_inferred_suspended", None, None)
                    for cell in complete.cells
                ),
            )

        def read_range(self, manifest, codes, start, end, *, frozen_outcomes=False, check=None):
            self.requested_dates.append(tuple(day for day in manifest.calendar_dates if start <= day <= end))
            return super().read_range(manifest, codes, start, end, frozen_outcomes=frozen_outcomes, check=check)

    source = History()
    owner = SharedHistoryProjection(ReadPublishedHistoryUseCase(source), monotonic=lambda: 0.0, settings=HistoryPreloadSettings(warn_after_seconds=300.0))
    cache = BuildHistoryProjectionCache(source, 61, owner, calendar=lambda: source.current.calendar_dates)

    cache.initialize(cancelled=lambda: False)

    assert len(source.current.calendar_dates) == 2000
    assert source.requested_dates == [source.current.calendar_dates[-125:-62], source.current.calendar_dates[-188:-125]]
    assert len(set(day for dates in source.requested_dates for day in dates)) == 126
    assert owner.timings.extension_rows == 126
    assert owner.scan_count == 1
    entry = cache.entries()["600001"]
    assert entry.context.sample_count == 61
    assert entry.context.latest_trade_date == source.current.data_cutoff.isoformat()


def test_one_preloader_runs_all_profile_callbacks_and_stops_its_thread():
    source = HistoryInput(252, 0, ("600001",))
    owner = SharedHistoryProjection(ReadPublishedHistoryUseCase(source), monotonic=lambda: 0.0, settings=HistoryPreloadSettings(warn_after_seconds=300.0))
    first, second = BuildHistoryProjectionCache(source, 251, owner), BuildHistoryProjectionCache(source, 61, owner)
    calls = []

    def initialize(cache, cancelled):
        calls.append(cache)
        cache.initialize(cancelled=cancelled)

    preloader = PublishedInputPreloader(first, initialize=lambda cancelled: initialize(first, cancelled))
    preloader.register(second, lambda cancelled: initialize(second, cancelled))
    assert preloader.start()
    # The finite worker finishes naturally; joining must not cancel before callbacks run.
    preloader._thread.join(timeout=2.0)
    assert preloader.stop(wait=True, deadline=ShutdownDeadline.start(2.0)).completed
    assert calls == [first, second]
    assert owner.scan_count == 1
    assert not preloader.start()


def test_one_profile_capacity_failure_does_not_discard_other_valid_projection():
    source = HistoryInput(252, 0, ("600001",))
    history = ReadPublishedHistoryUseCase(source)
    owner = SharedHistoryProjection(history, monotonic=lambda: 0.0, reserve_bytes=lambda _size: True, settings=HistoryPreloadSettings(warn_after_seconds=300.0))
    first = PublishedHistoryCache(
        history, lookback_sessions=251, monotonic=lambda: 0.0, reserve_bytes=lambda _size: False, projection_owner=owner
    )
    second = BuildHistoryProjectionCache(source, 61, owner)
    first.initialize(cancelled=lambda: False)
    assert first.entries() == {}
    assert first.status().maintenance_reason == "history_preload_capacity"
    assert second.loaded_identity == source.current.snapshot_hash
    assert owner.scan_count == 1


@pytest.mark.parametrize("cancel_after_reserve", (False, True))
def test_all_failed_profiles_release_shared_bars_reservation(cancel_after_reserve):
    source = HistoryInput(252, 0, ("600001",))
    history = ReadPublishedHistoryUseCase(source)
    reservations = []
    cancelled = [False]

    def reserve(size):
        reservations.append(size)
        cancelled[0] = cancel_after_reserve
        return True

    owner = SharedHistoryProjection(history, monotonic=lambda: 0.0, reserve_bytes=reserve, settings=HistoryPreloadSettings(warn_after_seconds=300.0))
    cache = PublishedHistoryCache(
        history, lookback_sessions=61, monotonic=lambda: 0.0, reserve_bytes=lambda _size: False, projection_owner=owner
    )
    cache.initialize(cancelled=lambda: cancelled[0])
    assert cache.entries() == {}
    assert reservations[0] > 0 and reservations[-1] == 0


def test_frozen_prices_read_one_batch_and_tomorrow_only_uses_mature_sessions():
    codes = ("600001", "600002")
    source = HistoryInput(61, 0, codes)
    history = ReadPublishedHistoryUseCase(source)
    cache = PublishedHistoryCache(
        history, outcome_history=history, lookback_sessions=61, monotonic=lambda: 0.0,
        projection_owner=SharedHistoryProjection(history, monotonic=lambda: 0.0, settings=HistoryPreloadSettings(300)),
    )
    first, signal, last = source.current.calendar_dates[-3:]
    assert cache.settlement_publication() is None
    with pytest.raises(MarketDataPendingError):
        cache.frozen_price_source()
    cache.record_maintenance("unavailable")
    with pytest.raises(MarketDataUnavailableError, match="history_snapshot_unavailable"):
        cache.frozen_price_source()
    cache.bind_outcome_manifest(source.current)
    assert cache.settlement_publication() == source.current.snapshot_hash
    prices = cache.frozen_price_source().read(codes, first, NOW.date(), lambda: None)
    assert source.reads == [codes]
    assert set(prices) == set(codes)
    for seat in prices.values():
        assert tuple(point.trade_date for point in seat.points) == source.current.calendar_dates[-4:]
        assert seat.tomorrow.next_date == signal and seat.tomorrow.next_raw_reference is not None
        assert seat.d25 is None
    targets = tuple(
        OutcomeTarget(code, Strategy.TOMORROW, day.isoformat(), code, 10.0, None)
        for code, day in zip(codes, (first, signal), strict=True)
    )
    before_close = NOW.combine(last, NOW.timetz())
    publication = source.current
    source.current = None
    with pytest.raises(MarketDataUnavailableError, match="history_snapshot_unavailable"):
        cache.read_tomorrow_close_evidence(targets, before_close)
    source.current = publication
    assert [item.code for item in cache.read_tomorrow_close_evidence(targets, before_close)] == ["600001"]
    assert [item.code for item in cache.read_tomorrow_close_evidence(targets, before_close.replace(hour=15))] == list(codes)


def test_shutdown_cancels_waiting_profiles_before_an_uninterruptible_catalog_read_finishes() -> None:
    reading = threading.Event()
    waiting = threading.Event()
    release = threading.Event()
    reads: list[str] = []

    class SlowHistory(HistoryInput):
        def manifest(self) -> PublishedHistoryManifest:
            reads.append("catalog")
            reading.set()
            assert release.wait(5)
            return self.current

    class WaitingProfile(PublishedHistoryCache):
        def _check_outcome_read(self) -> None:
            super()._check_outcome_read()
            waiting.set()

    source = SlowHistory(61, 0, ("600001",))
    history = ReadPublishedHistoryUseCase(source)
    owner = SharedHistoryProjection(history, monotonic=lambda: 0.0, settings=HistoryPreloadSettings(300))
    first, second, remaining = (
        profile(history, outcome_history=history, lookback_sessions=61, monotonic=lambda: 0.0, projection_owner=owner)
        for profile in (PublishedHistoryCache, WaitingProfile, PublishedHistoryCache)
    )
    signal = source.current.calendar_dates[-2]
    targets = (OutcomeTarget("frozen", Strategy.TOMORROW, signal.isoformat(), "600001", 10.0, None),)
    with ThreadPoolExecutor(max_workers=2) as pool:
        started = pool.submit(first.read_tomorrow_close_evidence, targets, NOW)
        try:
            assert reading.wait(1)
            queued = pool.submit(second.read_tomorrow_close_evidence, targets, NOW)
            assert waiting.wait(1)
            second.cancel_outcome_reads()
            with pytest.raises(InterruptedError, match="outcome_history_read_cancelled"):
                queued.result(timeout=1)
            assert not started.done() and reads == ["catalog"]
            first.cancel_outcome_reads()
        finally:
            release.set()
        with pytest.raises(InterruptedError, match="outcome_history_read_cancelled"):
            started.result(timeout=1)
    assert not source.reads
    assert len(remaining.read_tomorrow_close_evidence(targets, NOW)) == 1


def test_watched_prices_follow_a_verified_publication_without_changing_scoring_inputs():
    class Source(HistoryInput):
        identity = None

        def publication_identity(self, *, cancel_requested=None):
            return self.identity

    source = Source(61, 1, ("600001",))
    initial = source.current
    history = ReadPublishedHistoryUseCase(source)
    cache = PublishedHistoryCache(
        history, outcome_history=history, lookback_sessions=61, monotonic=lambda: 0.0,
        projection_owner=SharedHistoryProjection(history, monotonic=lambda: 0.0, settings=HistoryPreloadSettings(300)),
    )
    cache.observe_publication(lambda: False)
    with pytest.raises(MarketDataUnavailableError, match="history_snapshot_unavailable"):
        cache.frozen_price_source()
    source.identity = initial.snapshot_hash
    cache.observe_publication(lambda: False)
    first = cache.frozen_price_source()
    assert first.data_cutoff == initial.data_cutoff and cache.status().outcome_snapshot_hash is None
    cache.bind_outcome_manifest(initial)
    source.identity = "b" * 64
    cache.observe_publication(lambda: False)
    with pytest.raises(MarketDataUnavailableError, match="history_publication_unavailable"):
        cache.frozen_price_source()
    source.current = replace(HistoryInput(61, 0, ("600001",)).current, snapshot_hash=source.identity, sequence=2)
    latest = cache.frozen_price_source()
    assert latest.data_cutoff == source.current.data_cutoff > first.data_cutoff
    assert latest.snapshot_hash == source.identity and cache.frozen_price_source() is latest
    assert cache.status().outcome_snapshot_hash == initial.snapshot_hash
    for reader, count in ((first, 2), (latest, 3)):
        rows = reader.read(("600001",), initial.data_cutoff, latest.data_cutoff, lambda: None)
        assert len(rows["600001"].points) == count
        assert rows["600001"].points[0].trade_date == initial.calendar_dates[-2]
        assert (rows["600001"].tomorrow is not None) == (reader is latest)
    source.identity = None
    cache.observe_publication(lambda: False)
    with pytest.raises(MarketDataUnavailableError, match="history_snapshot_unavailable"):
        cache.frozen_price_source()


def test_online_eligibility_does_not_filter_immutable_outcome_history():
    source = HistoryInput(252, 0, ("600001", "600002"))
    history = ReadPublishedHistoryUseCase(source)
    cache = PublishedHistoryCache(
        history, outcome_history=history, lookback_sessions=61, monotonic=lambda: 0.0,
        projection_owner=SharedHistoryProjection(history, monotonic=lambda: 0.0, settings=HistoryPreloadSettings(warn_after_seconds=300)),
    )
    cache.initialize(cancelled=lambda: False, codes=frozenset({"600001"}))
    assert set(cache.entries()) == {"600001"}
    assert source.reads == []
    assert cache.status().outcome_snapshot_hash == source.current.snapshot_hash
    assert len(cache.read_outcome_bars(("600002",), NOW)["600002"]) == 61


@pytest.mark.parametrize(
    ("last_day_evidence", "expected"),
    (("paired", True), ("supplier_suspension", True), ("inferred_suspension", False),
     ("suspension_missing_close", False), ("reconstructed", False), ("missing", False)),
)
def test_d25_evidence_waits_for_published_t5_and_requires_four_observed_market_closes(last_day_evidence, expected):
    signal = date(2026, 4, 30)
    sessions = (signal, *(date(2026, 5, day) for day in (6, 7, 8, 11, 12)))
    observed = NOW.replace(month=5, day=12, hour=15)

    class History(HistoryInput):
        def read_range(self, manifest, codes, start, end, *, frozen_outcomes=False, check=None):
            assert manifest is self.current and frozen_outcomes and start == signal and end == sessions[-1]
            return super().read_range(manifest, codes, start, end, frozen_outcomes=frozen_outcomes, check=check)

        def window(self, code, dates):
            initial = super().window(code, dates)
            # A gap at T+1 does not change the D25 outcome dates.
            cells = [cell for cell in initial.cells if cell.trade_date != sessions[1]]
            last = cells[-1]
            assert last.unadjusted is not None and last.qfq is not None
            if last_day_evidence == "missing":
                cells.pop()
            elif last_day_evidence == "inferred_suspension":
                cells[-1] = PublishedHistoryCell(code, last.trade_date, "tencent_inferred_suspended", None, None)
            elif last_day_evidence == "reconstructed":
                cells[-1] = replace(last, qfq=replace(last.qfq, reconstructed_from=last.trade_date))
            elif last_day_evidence in ("supplier_suspension", "suspension_missing_close"):
                cells[-1] = replace(
                    last,
                    status="supplier_marked_suspended",
                    unadjusted=replace(last.unadjusted, trading_status="suspended", volume=0.0, amount=0.0),
                    qfq=replace(last.qfq, trading_status="suspended", volume=0.0, amount=0.0,
                                close_price=None if last_day_evidence == "suspension_missing_close" else last.qfq.close_price),
                )
            return replace(initial, cells=tuple(cells))

    source = History(6, 0, ("600001",))
    latest = replace(source.current, snapshot_hash="b" * 64, sequence=2, calendar_dates=sessions, data_cutoff=sessions[-1])
    source.current = replace(source.current, calendar_dates=sessions[:-1], data_cutoff=sessions[-2])
    history = ReadPublishedHistoryUseCase(source)
    cache = PublishedHistoryCache(
        history, outcome_history=history, lookback_sessions=61, monotonic=lambda: 0.0,
        projection_owner=SharedHistoryProjection(history, monotonic=lambda: 0.0, settings=HistoryPreloadSettings(warn_after_seconds=300)),
    )
    target = OutcomeTarget("frozen", Strategy.D25, signal.isoformat(), "600001", 10.0, None)
    assert cache.read_d25_close_evidence((target,), observed) == ()
    source.current = latest
    assert cache.read_d25_close_evidence((target,), observed - timedelta(seconds=1)) == ()
    assert source.reads == []

    evidence = cache.read_d25_close_evidence((target,), observed)

    assert bool(evidence) is expected
    assert source.reads == [("600001",)]
    if evidence:
        assert evidence[0].dates == sessions[2:]
        assert evidence[0].publication_hash == latest.snapshot_hash
        assert len(evidence[0].closes) == 4


def test_same_source_outcomes_remain_readable_when_online_projection_exceeds_capacity():
    source = HistoryInput(252, 0, ("600001",))
    history = ReadPublishedHistoryUseCase(source)
    cache = PublishedHistoryCache(
        history, outcome_history=history, lookback_sessions=61, monotonic=lambda: 0.0, reserve_bytes=lambda _size: False,
        projection_owner=SharedHistoryProjection(
            history, monotonic=lambda: 0.0,
            settings=HistoryPreloadSettings(warn_after_seconds=300.0),
        ),
    )
    cache.initialize(cancelled=lambda: False)
    assert cache.entries() == {}
    assert cache.status().outcome_snapshot_hash == source.current.snapshot_hash
    assert len(cache.read_outcome_bars(("600001",), NOW)["600001"]) == 61
