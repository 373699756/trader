from __future__ import annotations

import sqlite3
from dataclasses import replace
from datetime import date, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from tests.helpers.download.configuration import HistorySyncConfigurationFixture as HistorySyncConfiguration
from tests.helpers.download.history.history_supplier_router import Baseline, BuildHistoryRouter, Prices
from tests.helpers.download.history.infra.history_sync import (
    NOW,
    BuildCodeDownload,
    BuildHistoryConfiguration,
    EligibilitySupplier,
    FakeSupplier,
    ProgressRecorder,
    ReadHistorySnapshot,
)
from tests.helpers.download.history_fixtures import RunHistoryFixture
from tests.helpers.shared.configuration import SQLitePolicyFixture
from trader.bootstrap import ExecuteHistorySync
from trader.download.application.download_history import DownloadHistoryUseCase
from trader.download.domain.baostock_daily import BaoStockCalendar, BaoStockDailyCell, BaoStockSourceVersions
from trader.download.domain.history_control import HistorySnapshot
from trader.download.domain.history_price_qualification import QualifyPriceOverlap
from trader.download.domain.history_revision import HistoryRevision
from trader.download.domain.history_sync import HistorySyncProgress
from trader.download.domain.security_master import ListedSecurity
from trader.download.infra import history_sync_io as history_sync_module
from trader.download.infra.history_control_index import HistoryControlIndex
from trader.download.infra.history_direct_prices import HistoryDirectPrices
from trader.download.infra.history_download_index import HistoryDownloadIndex
from trader.download.infra.history_prices import HistoryPricePartition, HistoryPriceWriteSession
from trader.download.infra.history_snapshot_reader import HistorySnapshotReader
from trader.download.infra.history_sqlite_activity import HistorySQLiteActivity
from trader.download.infra.history_supplier_router import HistorySupplierRouter
from trader.download.infra.history_write_tuning import HistoryWriteTuning
from trader.download.infra.reference_index import SQLiteReferenceIndex
from trader.infra.sqlite_codec import EncodeDate
from trader.infra.sqlite_connection import OpenSQLiteConnection, SQLiteSession, SQLiteTransaction


@pytest.mark.parametrize("status", ("qfq_missing", "unadjusted_missing", "tencent_inferred_suspended"))
def test_retry_without_a_new_pair_preserves_existing_partial_fact(status):
    day = date(2026, 9, 10)
    complete = BuildCodeDownload("600001", (day,)).batch.cells[0]
    previous = replace(
        complete,
        status=status,
        unadjusted=complete.unadjusted if status == "qfq_missing" else None,
        qfq=complete.qfq if status == "unadjusted_missing" else None,
    )
    unknown = BaoStockDailyCell("600001", day, "unknown_missing", None, None)
    assert QualifyPriceOverlap((unknown,), (previous,), full_window=False) == (previous,)


def test_transient_month_reader_lock_allows_download_to_finish(tmp_path, monkeypatch):
    from trader.download.infra import history_sqlite_read_connection

    days = (date(2026, 9, 8), date(2026, 9, 9), date(2026, 9, 10))
    assert RunHistoryFixture(BuildHistoryConfiguration(tmp_path), FakeSupplier(days), clock=lambda: NOW).state == "completed"
    previous = ReadHistorySnapshot(tmp_path)
    original_connect = OpenSQLiteConnection
    failed = False

    class FirstReader:
        def __init__(self, connection):
            self.connection = connection

        def run(self, sql, *args):
            if sql == "PRAGMA cache_size=-8192":
                error = sqlite3.OperationalError("database is locked")
                error.sqlite_errorcode = sqlite3.SQLITE_BUSY
                raise error
            return self.connection.run(sql, *args)

        def close(self):
            self.connection.close()

        def __getattr__(self, name):
            return getattr(self.connection, name)

    def connect(*args, **kwargs):
        nonlocal failed
        connection = original_connect(*args, **kwargs)
        if not failed and args[0].name.startswith("prices_"):
            failed = True
            return FirstReader(connection)
        return connection

    monkeypatch.setattr(history_sqlite_read_connection, "OpenSQLiteConnection", connect)
    advanced = (*days[1:], date(2026, 9, 11))
    result = RunHistoryFixture(BuildHistoryConfiguration(tmp_path), FakeSupplier(advanced), clock=lambda: NOW + timedelta(days=1))
    assert failed and result.state == "completed" and result.unresolved_price_cells == 0
    assert ReadHistorySnapshot(tmp_path) != previous
    assert HistorySnapshotReader(tmp_path, sqlite_policy=SQLitePolicyFixture()).read_day(days[-1], previous)


def test_initial_cross_month_sync_batches_publication_proofs(tmp_path: Path) -> None:
    dates = (date(2026, 1, 30), date(2026, 2, 2), date(2026, 2, 3))
    progress = ProgressRecorder()
    observed = datetime(2026, 2, 3, 20, 30, tzinfo=ZoneInfo("Asia/Shanghai"))

    result = RunHistoryFixture(
        BuildHistoryConfiguration(tmp_path),
        FakeSupplier(dates),
        clock=lambda: observed,
        progress=progress,
    )

    assert result.state == "completed"
    preparation = tuple(value.state for value in progress.values if value.stage == "preparing_publication")
    assert preparation == ("started", "completed")
    checking = tuple(value for value in progress.values if value.stage == "checking_partitions")
    assert tuple(
        (value.state, value.completed_units, value.total_units, value.current_item) for value in checking
    ) == (
        ("started", 0, 1, "prices_2026.sqlite3"),
        ("completed", 1, 1, "prices_2026.sqlite3"),
    )
    sealing = tuple(value for value in progress.values if value.stage == "sealing_partitions")
    assert tuple(
        (value.state, value.completed_units, value.total_units, value.current_item) for value in sealing
    ) == (
        ("started", 0, 1, "prices_2026.sqlite3"),
        ("completed", 1, 1, "prices_2026.sqlite3"),
    )
    assert tuple(item.calendar_month for item in ReadHistorySnapshot(tmp_path).partitions) == (1, 2)


@pytest.mark.parametrize("cancel_during_check", [False, True])
def test_incremental_partition_check_heartbeats_preserve_the_published_snapshot(
    tmp_path, monkeypatch, cancel_during_check,
):
    days = (date(2026, 9, 8), date(2026, 9, 9), date(2026, 9, 10))
    config = BuildHistoryConfiguration(tmp_path)
    assert RunHistoryFixture(config, FakeSupplier(days), clock=lambda: NOW).state == "completed"
    previous = ReadHistorySnapshot(tmp_path)
    progress = ProgressRecorder()
    cancelled = False
    elapsed = 0.0
    original_check = HistoryPricePartition.changed_months_since

    def advance():
        nonlocal elapsed
        elapsed += 5.0
        return elapsed

    def check(prices, references):
        nonlocal cancelled
        assert progress.values[-1].stage == "checking_partitions"
        assert any(value.stage == "checking_partitions" and value.state == "started" for value in progress.values)
        before = len(progress.values)
        result = original_check(prices, references)
        assert len(progress.values) > before
        assert progress.values[-1].stage == "checking_partitions"
        assert progress.values[-1].state == "waiting"
        cancelled = cancel_during_check
        prices._activity.tick()
        return result

    monkeypatch.setattr(
        history_sync_module, "HistorySQLiteActivity",
        lambda report, cancel: HistorySQLiteActivity(report, cancel, monotonic=advance),
    )
    monkeypatch.setattr(HistoryPricePartition, "changed_months_since", check)
    advanced = (*days[1:], date(2026, 9, 11))
    result = RunHistoryFixture(
        config, FakeSupplier(advanced), clock=lambda: NOW + timedelta(days=1),
        progress=progress, cancel_requested=lambda: cancelled,
    )
    assert result.state == ("cancelled" if cancel_during_check else "completed")
    if cancel_during_check:
        assert ReadHistorySnapshot(tmp_path) == previous
        assert not any(value.stage == "publishing_snapshot" for value in progress.values)
    else:
        assert ReadHistorySnapshot(tmp_path).sequence == previous.sequence + 1
    assert HistorySnapshotReader(tmp_path, sqlite_policy=SQLitePolicyFixture()).read_day(days[-1], previous)


@pytest.mark.parametrize("cancel_during_check", (False, True))
def test_annual_publication_check_recovers_new_observations_and_keeps_unchanged_months(tmp_path, monkeypatch, cancel_during_check):
    days = (date(2025, 12, 31), date(2026, 1, 2), date(2026, 2, 2))
    references = []
    for day in days:
        partition = HistoryPricePartition(tmp_path / f"prices_{day.year}.sqlite3", day.year, day.month, sqlite_policy=SQLitePolicyFixture())
        partition.initialize()
        cell = BuildCodeDownload("600001", (day,)).batch.cells[0]
        partition.save_revisions((HistoryRevision(1, "main", cell, None, None, None),))
        references.append(partition.seal(1))
    previous = HistorySnapshot(1, days[-1], days[-1], "a" * 64, "b" * 64, "c" * 64, tuple(references))
    january = HistoryPricePartition(tmp_path / "prices_2026.sqlite3", 2026, 1, sqlite_policy=SQLitePolicyFixture())
    old_rows = january.read_day(days[1], snapshot_sequence=previous.sequence)
    january.save_revisions((replace(old_rows[0], first_seen_sequence=previous.sequence + 1),))
    probes = []
    cancelled = False
    original = HistoryPricePartition.changed_months_since
    receipts = {path: path.read_bytes() for path in tmp_path.glob("*.sha256")}

    def probe(partition, references):
        nonlocal cancelled
        probes.append((partition._calendar_year, tuple(item.calendar_month for item in references)))
        cancelled = cancel_during_check and partition._calendar_year == 2026
        return original(partition, references)

    monkeypatch.setattr(HistoryPricePartition, "changed_months_since", probe)
    prices = HistoryDirectPrices(
        tmp_path, previous.sequence + 1, previous, HistorySQLiteActivity(lambda: None, lambda: cancelled),
        sqlite_policy=SQLitePolicyFixture(),
    )
    if cancel_during_check:
        with pytest.raises(KeyboardInterrupt):
            prices.publishable_partitions(days, lambda *_: None)
        assert {path: path.read_bytes() for path in receipts} == receipts
        assert january.read_day(days[1], snapshot_sequence=previous.sequence) == old_rows
        return
    actual = prices.publishable_partitions(days, lambda *_: None)

    assert probes == [(2025, (12,)), (2026, (1, 2))]
    before = {(item.calendar_year, item.calendar_month): item for item in previous.partitions}
    after = {(item.calendar_year, item.calendar_month): item for item in actual}
    assert after[(2025, 12)] == before[(2025, 12)]
    assert after[(2026, 2)] == before[(2026, 2)]
    assert after[(2026, 1)].sequence == previous.sequence + 1
    assert after[(2026, 1)].row_count == before[(2026, 1)].row_count
    assert january.read_day(days[1], snapshot_sequence=previous.sequence) == old_rows


def test_initial_sync_publishes_verified_snapshot_and_same_cutoff_is_noop(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    dates = (date(2026, 9, 8), date(2026, 9, 9), date(2026, 9, 10))
    supplier = FakeSupplier(dates)

    completed = RunHistoryFixture(BuildHistoryConfiguration(tmp_path), supplier, clock=lambda: NOW)
    assert supplier.events == ["tencent", "tencent"]
    state = HistoryControlIndex(tmp_path / "catalog.sqlite3", sqlite_policy=SQLitePolicyFixture()).load_state()
    snapshot = state.published_snapshot
    assert snapshot is not None
    assert len(HistorySnapshotReader(tmp_path, sqlite_policy=SQLitePolicyFixture()).read_day(dates[-1], snapshot)) == 2
    monkeypatch.setattr(
        HistoryPricePartition,
        "verify",
        classmethod(lambda _cls, _path, _reference, _progress=None: pytest.fail("routine sync reverified snapshot")),
    )
    repeated = RunHistoryFixture(BuildHistoryConfiguration(tmp_path), supplier, clock=lambda: NOW)

    assert completed.state == "completed"
    assert completed.data_cutoff == dates[-1]
    assert repeated.state == "already_current"
    assert len(supplier.calls) == 2
    assert tuple(item.relative_path for item in snapshot.partitions) == ("prices_2026.sqlite3",)


@pytest.mark.parametrize("advance", (False, True))
@pytest.mark.parametrize("damage", ("file", "file_and_receipt", "receipt", "bytes"))
def test_invalid_published_year_fails_before_dispatch_or_resealing(tmp_path, advance, damage):
    days = tuple(date(2026, 9, 8) + timedelta(days=index) for index in range(4))
    configuration = BuildHistoryConfiguration(tmp_path)
    assert RunHistoryFixture(configuration, FakeSupplier(days[:3]), clock=lambda: NOW).state == "completed"
    previous = ReadHistorySnapshot(tmp_path)
    annual = tmp_path / "prices_2026.sqlite3"
    receipt = tmp_path / "prices_2026.sqlite3.sha256"
    if damage in ("file", "file_and_receipt"):
        annual.unlink()
    if damage in ("receipt", "file_and_receipt"):
        receipt.unlink()
    if damage == "bytes":
        with annual.open("ab") as stream:
            stream.write(b"damaged")
    receipt_before = receipt.read_bytes() if receipt.exists() else None
    supplier = FakeSupplier(days[1:] if advance else days[:3])
    result = RunHistoryFixture(configuration, supplier, clock=lambda: NOW + timedelta(days=int(advance)))
    assert result.state == "failed" and not supplier.calls
    assert ReadHistorySnapshot(tmp_path) == previous
    assert annual.exists() == (damage in ("bytes", "receipt"))
    assert (receipt.read_bytes() if receipt.exists() else None) == receipt_before


def test_restoring_an_older_sealed_year_cannot_hide_a_published_month(tmp_path):
    days = (date(2026, 8, 30), date(2026, 8, 31), date(2026, 9, 1), date(2026, 9, 2))
    config = BuildHistoryConfiguration(tmp_path)
    base = NOW.replace(month=9, day=1)
    assert RunHistoryFixture(config, FakeSupplier(days[:3]), clock=lambda: base).state == "completed"
    files = (tmp_path / "prices_2026.sqlite3", tmp_path / "prices_2026.sqlite3.sha256")
    original = tuple(path.read_bytes() for path in files)
    supplier = FakeSupplier(days[1:])
    assert RunHistoryFixture(config, supplier, clock=lambda: base + timedelta(days=1)).state == "completed"
    previous = ReadHistorySnapshot(tmp_path)
    assert len({part.sequence for part in previous.partitions}) == 2
    assert RunHistoryFixture(config, supplier, clock=lambda: base + timedelta(days=1)).state == "already_current"
    for path, contents in zip(files, original, strict=True):
        path.write_bytes(contents)
    supplier.calls.clear()
    failed = RunHistoryFixture(config, supplier, clock=lambda: base + timedelta(days=1))
    assert failed.state == "failed" and failed.reason == "history_published_price_identity_conflict"
    assert not supplier.calls and ReadHistorySnapshot(tmp_path) == previous


@pytest.mark.parametrize("damaged", (False, True))
@pytest.mark.parametrize("sealed", (False, True))
def test_only_intact_pending_price_writes_can_resume(tmp_path, monkeypatch, damaged, sealed):
    days = tuple(date(2026, 9, 8) + timedelta(days=offset) for offset in range(4))
    config = BuildHistoryConfiguration(tmp_path)
    assert RunHistoryFixture(config, FakeSupplier(days[:3]), clock=lambda: NOW).state == "completed"
    previous = ReadHistorySnapshot(tmp_path)
    supplier = FakeSupplier(days[1:])

    def interrupt(*_args, **_kwargs):
        raise OSError("interrupted_before_publication")

    with monkeypatch.context() as patch:
        if sealed:
            patch.setattr(history_sync_module, "PublishHistorySnapshot", interrupt)
        else:
            patch.setattr(HistoryDirectPrices, "publishable_partitions", interrupt)
        interrupted = RunHistoryFixture(config, supplier, clock=lambda: NOW + timedelta(days=1))
        assert interrupted.state == "failed" and ReadHistorySnapshot(tmp_path) == previous

    if damaged:
        with SQLiteSession(tmp_path / "prices_2026.sqlite3") as connection, SQLiteTransaction(connection):
            connection.run("UPDATE daily_price_revision SET content_hash=zeroblob(32) WHERE trade_date=?",
                           (EncodeDate(days[0]),))
    supplier.calls.clear()
    resumed = RunHistoryFixture(config, supplier, clock=lambda: NOW + timedelta(days=1))
    assert not supplier.calls
    if damaged:
        assert resumed.state == "failed" and ReadHistorySnapshot(tmp_path) == previous
    else:
        assert resumed.state == "completed", resumed.reason
        assert ReadHistorySnapshot(tmp_path).sequence == previous.sequence + 1


@pytest.mark.parametrize(
    "day,hour,expected_cutoff",
    ((23, 10, date(2026, 10, 22)), (23, 20, date(2026, 10, 22)),
     (25, 12, date(2026, 10, 23)), (26, 20, date(2026, 10, 23)),
     (29, 20, date(2026, 10, 26))),
)
def test_history_sync_uses_previous_open_session(tmp_path, day, hour, expected_cutoff):
    days = tuple(date(2026, 10, day) for day in (20, 21, 22, 23, 26, 29))
    observed = datetime(2026, 10, day, hour, tzinfo=ZoneInfo("Asia/Shanghai"))
    prices = Prices()
    result = RunHistoryFixture(BuildHistoryConfiguration(tmp_path), BuildHistoryRouter(Baseline(days), prices), clock=lambda: observed)

    assert result.state == "completed"
    assert result.data_cutoff == expected_cutoff
    assert prices.calls and all(dates[-1] == expected_cutoff for dates in prices.calls)


@pytest.fixture
def earlier_target(tmp_path: Path) -> tuple[HistorySupplierRouter, Prices]:
    # Prepare the older request before the competing publisher advances the
    # reference. Resuming it must never reactivate an earlier observation.
    days = tuple(date(2026, 9, day) for day in (7, 8, 9))
    prices = Prices()
    router = BuildHistoryRouter(Baseline(days), prices)
    reference = router._reference
    index = SQLiteReferenceIndex(
        BuildHistoryConfiguration(tmp_path).reference_root / "company_st.sqlite3", sqlite_policy=SQLitePolicyFixture()
    )
    index.publish(reference, reference.st_evidence)
    return router, prices


@pytest.mark.parametrize(
    "sessions,published_codes,expected_reason,gaps,stocks,first_missing,last_missing",
    (
        (4, ("600001", "600002"), None, 0, 0, None, None),
        (3, ("600001", "600002"), "history_price_absent", 2, 2, date(2026, 9, 7), date(2026, 9, 7)),
        (4, ("600001",), "history_code_unpublished", 3, 1, date(2026, 9, 7), date(2026, 9, 9)),
    ),
)
def test_earlier_history_target_checks_published_dates_and_members(
    tmp_path, earlier_target, sessions, published_codes, expected_reason, gaps, stocks, first_missing, last_missing,
):
    days = tuple(date(2026, 9, day) for day in (7, 8, 9, 10))
    config = BuildHistoryConfiguration(tmp_path)
    first = RunHistoryFixture(
        replace(config, sessions=sessions), EligibilitySupplier(days, eligible_codes=published_codes, excluded_status="ever_st"),
        clock=lambda: NOW + timedelta(days=1),
    )
    assert first.published, first.reason
    published = ReadHistorySnapshot(tmp_path)
    request, supplier = earlier_target
    result = ExecuteHistorySync(config, request, sqlite_policy=SQLitePolicyFixture(), clock=lambda: NOW)
    assert result.state == "already_current" and result.needs_retry == bool(gaps)
    assert result.price_gap_summary.stocks == stocks and result.unresolved_price_cells == gaps
    assert [(item.reason, item.cells) for item in result.price_gap_summary.reasons] == (
        [(expected_reason, gaps)] if expected_reason else []
    )
    assert (result.price_gap_summary.first_date, result.price_gap_summary.last_date) == (first_missing, last_missing)
    assert not supplier.calls and ReadHistorySnapshot(tmp_path) == published


def test_earlier_target_counts_published_gaps_despite_unpublished_repair(tmp_path, monkeypatch, earlier_target):
    days = tuple(date(2026, 9, day) for day in (7, 8, 9, 10))
    config = replace(BuildHistoryConfiguration(tmp_path), sessions=4)
    newer_run = NOW + timedelta(days=1)
    first = RunHistoryFixture(config, FakeSupplier(days, fail_code="600001"), clock=lambda: newer_run)
    assert first.published and first.unresolved_price_cells == 4
    published = ReadHistorySnapshot(tmp_path)

    def interrupt(*_args):
        raise KeyboardInterrupt

    monkeypatch.setattr(history_sync_module, "PublishHistorySnapshot", interrupt)
    assert RunHistoryFixture(config, FakeSupplier(days), clock=lambda: newer_run).state == "cancelled"
    index = HistoryDownloadIndex(tmp_path / "catalog.sqlite3", sqlite_policy=SQLitePolicyFixture())
    pending = index.pending(published.sequence)
    assert pending is not None
    tasks = index.tasks()
    assert not index.gaps_by_code(days)
    request, supplier = earlier_target
    result = ExecuteHistorySync(
        replace(config, sessions=3), request, sqlite_policy=SQLitePolicyFixture(), clock=lambda: NOW
    )
    assert result.reason == "history_price_gaps_remaining" and result.unresolved_price_cells == 3
    assert result.price_gap_summary.stocks == 1
    assert (result.price_gap_summary.first_date, result.price_gap_summary.last_date) == (days[0], days[2])
    assert result.price_gap_summary.reasons[0].reason == "unknown_missing"
    assert not supplier.calls and ReadHistorySnapshot(tmp_path) == published
    assert index.pending(published.sequence) == pending and index.tasks() == tasks


def test_earlier_target_requires_public_catalog_receipt_without_resealing(tmp_path, earlier_target):
    days = tuple(date(2026, 9, day) for day in (7, 8, 9, 10))
    config = BuildHistoryConfiguration(tmp_path)
    first = RunHistoryFixture(
        replace(config, sessions=4), FakeSupplier(days), clock=lambda: NOW + timedelta(days=1),
    )
    assert first.published
    receipt = tmp_path / "catalog.sqlite3.sha256"
    receipt.unlink()
    request, supplier = earlier_target
    result = ExecuteHistorySync(config, request, sqlite_policy=SQLitePolicyFixture(), clock=lambda: NOW)
    assert (result.state, result.reason) == ("failed", "history_control_invalid")
    assert not receipt.exists() and not supplier.calls and result.snapshot_hash == first.snapshot_hash


def test_shorter_window_ignores_older_gaps_without_changing_the_publication(tmp_path):
    days = tuple(date(2026, 9, day) for day in (6, 7, 8, 9))

    class FirstDayGap(Prices):
        def fetch_window(self, security, dates, **kwargs):
            window = super().fetch_window(security, dates, **kwargs)
            first = replace(window.cells[0], status="qfq_missing", qfq=None)
            return replace(window, cells=(first, *window.cells[1:]))

    prices = FirstDayGap()
    router = BuildHistoryRouter(Baseline(days), prices)
    config = BuildHistoryConfiguration(tmp_path)
    first = RunHistoryFixture(replace(config, sessions=4), router, clock=lambda: NOW)
    assert first.published and first.unresolved_price_cells == 2
    previous = ReadHistorySnapshot(tmp_path)
    prices.calls.clear()

    result = RunHistoryFixture(config, router, clock=lambda: NOW)
    assert result.state == "already_current" and not result.needs_retry
    assert not prices.calls and ReadHistorySnapshot(tmp_path) == previous
    index = HistoryDownloadIndex(tmp_path / "catalog.sqlite3", sqlite_policy=SQLitePolicyFixture())
    assert index.gaps_by_code(days) == {"600001": days[:1], "600002": days[:1]}


def test_same_window_length_reuses_earlier_days_retained_by_incremental_publication(tmp_path, earlier_target):
    days = tuple(date(2026, 9, day) for day in (7, 8, 9, 10))
    config = BuildHistoryConfiguration(tmp_path)
    assert RunHistoryFixture(config, FakeSupplier(days[:3]), clock=lambda: NOW).published
    newer = RunHistoryFixture(config, FakeSupplier(days[1:]), clock=lambda: NOW + timedelta(days=1))
    assert newer.published
    request, supplier = earlier_target
    result = ExecuteHistorySync(config, request, sqlite_policy=SQLitePolicyFixture(), clock=lambda: NOW)
    assert result.state == "already_current" and not result.needs_retry and not supplier.calls
    snapshot = ReadHistorySnapshot(tmp_path)
    assert snapshot.content_hash == result.snapshot_hash == newer.snapshot_hash
    reader = HistorySnapshotReader(tmp_path, sqlite_policy=SQLitePolicyFixture())
    assert all(len(reader.read_day(day, snapshot)) == 2 for day in days[:3])


def test_earlier_target_rejects_unsealed_candidate_year_even_when_published_rows_are_complete(
    tmp_path, monkeypatch, earlier_target,
):
    days = tuple(date(2026, 9, day) for day in (7, 8, 9, 10, 11))
    config = replace(BuildHistoryConfiguration(tmp_path), sessions=4)
    first = RunHistoryFixture(config, FakeSupplier(days[:-1]), clock=lambda: NOW + timedelta(days=1))
    assert first.published
    receipt = tmp_path / "prices_2026.sqlite3.sha256"
    original = receipt.read_bytes()

    def interrupt(*_args):
        raise KeyboardInterrupt

    monkeypatch.setattr(history_sync_module, "PublishHistorySnapshot", interrupt)
    assert RunHistoryFixture(config, FakeSupplier(days), clock=lambda: NOW + timedelta(days=2)).state == "cancelled"
    catalog = tmp_path / "catalog.sqlite3"
    HistoryControlIndex(catalog, sqlite_policy=SQLitePolicyFixture()).publish_file()
    receipt.write_bytes(original)
    index = HistoryDownloadIndex(catalog, sqlite_policy=SQLitePolicyFixture())
    pending = index.pending(ReadHistorySnapshot(tmp_path).sequence)
    assert pending is not None
    request, supplier = earlier_target
    result = ExecuteHistorySync(
        replace(config, sessions=3), request, sqlite_policy=SQLitePolicyFixture(), clock=lambda: NOW
    )
    assert (result.state, result.reason) == ("failed", "sqlite_publication_checksum_mismatch")
    assert not supplier.calls and receipt.read_bytes() == original
    assert result.snapshot_hash == first.snapshot_hash and index.pending(ReadHistorySnapshot(tmp_path).sequence) == pending


@pytest.mark.parametrize("gap", [1, 7, 14])
def test_incremental_updates_only_new_days_and_keeps_cumulative_history(tmp_path, gap):
    days = tuple(date(2026, 8, 1) + timedelta(days=index) for index in range(40))
    supplier = FakeSupplier(days[:20])
    configuration = HistorySyncConfiguration(
        tmp_path, sessions=20, reread_sessions=5, minimum_free_bytes=0, reference_root=(tmp_path).parent / "reference"
    )
    first_now = NOW.replace(month=8, day=20)
    first = RunHistoryFixture(configuration, supplier, clock=lambda: first_now)
    assert first.state == "completed", first.reason
    old_snapshot = ReadHistorySnapshot(tmp_path)
    old_rows = HistorySnapshotReader(tmp_path, sqlite_policy=SQLitePolicyFixture()).read_day(days[0], old_snapshot)
    supplier.calls.clear()
    new_now = first_now + timedelta(days=gap)
    supplier.dates = days[: 20 + gap]
    result = RunHistoryFixture(configuration, supplier, clock=lambda: new_now)
    assert result.state == "completed", result.reason
    assert len(supplier.calls) == 2
    assert all(len(requested) == gap + 5 for _, requested in supplier.calls)
    published_snapshot = ReadHistorySnapshot(tmp_path)
    reader = HistorySnapshotReader(tmp_path, sqlite_policy=SQLitePolicyFixture())
    assert reader.read_day(days[0], old_snapshot) == old_rows
    assert reader.read_day(days[0], published_snapshot) == old_rows
    assert len(reader.read_day(new_now.date(), published_snapshot)) == 2
    assert not tuple(tmp_path.rglob("*.pending.sqlite3"))
    assert not (tmp_path / ".tencent-stage").exists()


def test_partial_tencent_pairs_are_committed_without_baostock(tmp_path):
    days = (date(2026, 9, 8), date(2026, 9, 9), date(2026, 9, 10))

    class Partial(FakeSupplier):
        def fetch_tencent_window(self, security, dates):
            window = super().fetch_tencent_window(security, dates)
            return replace(
                window,
                cells=tuple(
                    replace(cell, status="qfq_missing", qfq=None) if cell.trade_date == days[-1] else cell
                    for cell in window.cells
                ),
            )

    supplier = Partial(days)
    result = RunHistoryFixture(BuildHistoryConfiguration(tmp_path), supplier, clock=lambda: NOW)
    assert result.state == "completed", result.reason
    assert result.unresolved_price_cells == 2
    assert supplier.events == ["tencent"] * 2
    rows = HistorySnapshotReader(tmp_path, sqlite_policy=SQLitePolicyFixture()).read_day(days[-1], ReadHistorySnapshot(tmp_path))
    assert len(rows) == 2 and all(row.cell.status == "qfq_missing" and row.cell.qfq is None for row in rows)


def test_tencent_request_failure_publishes_explicit_gaps_and_next_run_repairs(tmp_path):
    days = (date(2026, 9, 8), date(2026, 9, 9), date(2026, 9, 10))

    class FailingTencent(FakeSupplier):
        def fetch_tencent_window(self, security, dates):
            if security.code == self.fail_code:
                self.events.append("tencent")
                self.calls.append((security.code, dates))
                raise RuntimeError("tencent_qfq_request_failed")
            return super().fetch_tencent_window(security, dates)

    supplier = FailingTencent(days, fail_code="600001")
    result = RunHistoryFixture(BuildHistoryConfiguration(tmp_path), supplier, clock=lambda: NOW)
    assert result.state == "completed", result.reason
    assert result.unresolved_price_cells == 3
    assert "baostock_prices" not in supplier.events
    supplier.fail_code = None
    supplier.calls.clear()
    repaired = RunHistoryFixture(BuildHistoryConfiguration(tmp_path), supplier, clock=lambda: NOW)
    assert repaired.state == "completed", repaired.reason
    assert repaired.unresolved_price_cells == 0
    assert [code for code, _ in supplier.calls] == ["600001"]


def test_publication_failure_resumes_without_redownloading(tmp_path, monkeypatch):
    days = (date(2026, 9, 8), date(2026, 9, 9), date(2026, 9, 10))
    supplier = FakeSupplier(days)
    original = history_sync_module.PublishHistorySnapshot

    def fail(*args):
        raise OSError("disk_full")

    monkeypatch.setattr(history_sync_module, "PublishHistorySnapshot", fail)
    failed = RunHistoryFixture(BuildHistoryConfiguration(tmp_path), supplier, clock=lambda: NOW)
    assert failed.state == "failed"
    assert HistoryControlIndex(tmp_path / "catalog.sqlite3", sqlite_policy=SQLitePolicyFixture()).load_state().published_snapshot is None
    monkeypatch.setattr(history_sync_module, "PublishHistorySnapshot", original)
    supplier.calls.clear()
    result = RunHistoryFixture(BuildHistoryConfiguration(tmp_path), supplier, clock=lambda: NOW)
    assert result.state == "completed", result.reason
    assert not supplier.calls


def test_unpublished_gap_repair_resumes_same_sequence_without_changing_complete_rows(tmp_path, monkeypatch):
    days = (date(2026, 9, 8), date(2026, 9, 9), date(2026, 9, 10))

    class PendingSupplier(FakeSupplier):
        def fetch_tencent_window(self, security, dates):
            if security.code == self.fail_code:
                raise RuntimeError("tencent_request_failed")
            return super().fetch_tencent_window(security, dates)

    supplier = PendingSupplier(days, fail_code="600001")
    original_publish = history_sync_module.PublishHistorySnapshot

    def fail_publish(*args):
        raise OSError("publication_failed")

    monkeypatch.setattr(history_sync_module, "PublishHistorySnapshot", fail_publish)
    first = RunHistoryFixture(BuildHistoryConfiguration(tmp_path), supplier, clock=lambda: NOW)
    assert first.state == "failed"
    assert HistoryControlIndex(tmp_path / "catalog.sqlite3", sqlite_policy=SQLitePolicyFixture()).load_state().published_snapshot is None
    assert HistoryDownloadIndex(tmp_path / "catalog.sqlite3", sqlite_policy=SQLitePolicyFixture()).gaps_by_code().get("600001", ()) == days
    month = HistoryPricePartition(tmp_path / "prices_2026.sqlite3", 2026, 9, sqlite_policy=SQLitePolicyFixture())
    assert month.read_code("600001", days[0], days[-1], snapshot_sequence=1)[0].cell.status == "unknown_missing"
    complete_before = month.read_code("600002", days[0], days[-1], snapshot_sequence=1)

    supplier.fail_code = None
    monkeypatch.setattr(history_sync_module, "PublishHistorySnapshot", original_publish)
    resumed = RunHistoryFixture(BuildHistoryConfiguration(tmp_path), supplier, clock=lambda: NOW)

    assert resumed.state == "completed", resumed.reason
    assert resumed.snapshot_hash is not None
    assert ReadHistorySnapshot(tmp_path).sequence == 1
    assert [code for code, _ in supplier.calls].count("600001") == 1
    repaired = month.read_code("600001", days[0], days[-1], snapshot_sequence=1)
    assert len(repaired) == len(days)
    assert all(row.cell.status == "complete" for row in repaired)
    assert month.read_code("600002", days[0], days[-1], snapshot_sequence=1) == complete_before


@pytest.mark.parametrize("initial_status", ("unknown_missing", "qfq_missing"))
def test_pending_batch_replaces_incomplete_day_before_first_publication(tmp_path, monkeypatch, initial_status):
    from trader.download.domain.history_supplier_failure import HistorySupplierPendingError
    from trader.download.infra.history_download_index import HistoryDownloadIndex

    days = tuple(date(2026, 9, 3) + timedelta(days=index) for index in range(8))

    def configuration(root):
        return HistorySyncConfiguration(
            root, sessions=8, reread_sessions=5, minimum_free_bytes=0, reference_root=(root).parent / "reference"
        )

    class PartialFirstRun(FakeSupplier):
        partial = True

        def fetch_tencent_window(self, security, dates):
            window = super().fetch_tencent_window(security, dates)
            if not self.partial or security.code != "600001":
                return window
            raise HistorySupplierPendingError(
                replace(
                    window,
                    cells=tuple(
                        replace(
                            cell,
                            status=initial_status,
                            unadjusted=None if initial_status == "unknown_missing" else cell.unadjusted,
                            qfq=None,
                        )
                        if cell.trade_date == days[0]
                        else cell
                        for cell in window.cells
                    ),
                )
            )

    root = tmp_path / "resumed"
    supplier = PartialFirstRun(days)
    publish = history_sync_module.PublishHistorySnapshot

    def interrupt_publication(*_args):
        raise OSError("fixture_publication_interrupted")

    monkeypatch.setattr(history_sync_module, "PublishHistorySnapshot", interrupt_publication)
    assert RunHistoryFixture(configuration(root), supplier, clock=lambda: NOW).state == "failed"
    assert HistoryControlIndex(root / "catalog.sqlite3", sqlite_policy=SQLitePolicyFixture()).load_state().published_snapshot is None
    assert len(HistoryDownloadIndex(root / "catalog.sqlite3", sqlite_policy=SQLitePolicyFixture()).gaps_by_code().get("600001", ())) == 1

    monkeypatch.setattr(history_sync_module, "PublishHistorySnapshot", publish)
    supplier.partial = False
    supplier.calls.clear()
    resumed = RunHistoryFixture(configuration(root), supplier, clock=lambda: NOW)
    assert resumed.state == "completed" and resumed.unresolved_price_cells == 0
    assert supplier.calls == [("600001", (days[0], *days[-5:]))]
    published_snapshot = ReadHistorySnapshot(root)
    assert len(HistorySnapshotReader(root, sqlite_policy=SQLitePolicyFixture()).read_day(days[0], published_snapshot)) == 2
    clean = tmp_path / "clean"
    assert RunHistoryFixture(configuration(clean), FakeSupplier(days), clock=lambda: NOW).state == "completed"
    clean_snapshot = ReadHistorySnapshot(clean)
    assert published_snapshot.data_cutoff == clean_snapshot.data_cutoff
    assert published_snapshot.universe_hash == clean_snapshot.universe_hash
    assert sum(item.row_count for item in published_snapshot.partitions) == sum(
        item.row_count for item in clean_snapshot.partitions
    )


def test_new_process_reuses_committed_months_before_progress_update(tmp_path, monkeypatch):
    from trader.download.infra.history_download_index import HistoryDownloadIndex

    days = (date(2026, 8, 31), date(2026, 9, 1), date(2026, 9, 2))
    supplier = FakeSupplier(days)
    original = HistoryDownloadIndex.finish

    def fail(*args):
        raise OSError("checkpoint_failed")

    monkeypatch.setattr(HistoryDownloadIndex, "finish", fail)
    assert RunHistoryFixture(BuildHistoryConfiguration(tmp_path), supplier, clock=lambda: NOW).state == "failed"
    monkeypatch.setattr(HistoryDownloadIndex, "finish", original)
    supplier.calls.clear()
    result = RunHistoryFixture(BuildHistoryConfiguration(tmp_path), supplier, clock=lambda: NOW)
    assert result.state == "completed", result.reason
    assert not supplier.calls


def test_database_write_failure_is_fatal_not_baostock_retry(tmp_path, monkeypatch):
    days = (date(2026, 9, 8), date(2026, 9, 9), date(2026, 9, 10))
    supplier = FakeSupplier(days)

    def fail(*args):
        raise OSError("disk_full")

    monkeypatch.setattr(HistoryPriceWriteSession, "save_revision_batches", fail)
    result = RunHistoryFixture(BuildHistoryConfiguration(tmp_path), supplier, clock=lambda: NOW)
    assert result.state == "failed"
    assert "baostock_prices" not in supplier.events


@pytest.mark.parametrize("boundary", ("read", "read_cleanup", "write", "checkpoint"))
def test_failure_reports_actual_boundary_without_payload_and_preserves_snapshot(
    tmp_path, monkeypatch, capsys, boundary
):
    from trader.download.entrypoints.history_sync_progress import StderrHistorySyncProgress
    from trader.download.infra.history_direct_prices import HistoryDirectPrices
    from trader.download.infra.history_download_index import HistoryDownloadIndex

    days = (date(2026, 9, 8), date(2026, 9, 9), date(2026, 9, 10))
    config = BuildHistoryConfiguration(tmp_path)
    assert RunHistoryFixture(config, FakeSupplier(days), clock=lambda: NOW).state == "completed"
    previous = ReadHistorySnapshot(tmp_path)

    def fail(*args):
        try:
            raise sqlite3.OperationalError("private payload token=secret /private/data/file")
        except sqlite3.Error as exc:
            raise RuntimeError("private wrapper text") from exc

    if boundary.startswith("read"):
        monkeypatch.setattr(HistoryDirectPrices, "read_for_download", fail)
        if boundary == "read_cleanup":

            def fail_close(*args):
                raise RuntimeError("cleanup_failure")

            monkeypatch.setattr(HistoryDirectPrices, "close_pipeline", fail_close)
    elif boundary == "write":
        monkeypatch.setattr(HistoryPriceWriteSession, "save_revision_batches", fail)
    else:
        monkeypatch.setattr(HistoryDownloadIndex, "finish", fail)
    reporter = StderrHistorySyncProgress(monotonic=lambda: 0)
    reporter.publish(HistorySyncProgress("tencent_history", "completed", 1, 2, "600361"))
    advanced = FakeSupplier((*days[1:], date(2026, 9, 11)))
    result = RunHistoryFixture(config, advanced, clock=lambda: NOW + timedelta(days=1), progress=reporter)
    reporter.publish_result(result)
    assert result.state == "failed" and result.reason == "history_sqlite_failed"
    assert ReadHistorySnapshot(tmp_path) == previous
    output = capsys.readouterr().err
    assert "OperationalError" in output and "test_history_sync.py:fail:" in output
    assert "secret" not in output and "private" not in output
    final = output.splitlines()[-1]
    assert "600361" not in final
    if boundary.startswith("read"):
        assert "股票 600001" in final
    else:
        label = "下载断点提交" if boundary == "checkpoint" else "正式月库提交"
        assert label in final and "股票" not in final


def test_file_fingerprint_rejects_unpublished_changes_and_preserves_old_sequence(tmp_path):
    from trader.download.domain.history_revision import HistoryRevision
    from trader.download.infra.history_prices import HistoryPricePartitionError

    days = (date(2026, 9, 8), date(2026, 9, 9), date(2026, 9, 10))
    assert RunHistoryFixture(BuildHistoryConfiguration(tmp_path), FakeSupplier(days), clock=lambda: NOW).state == "completed"
    snapshot = ReadHistorySnapshot(tmp_path)
    path = tmp_path / "prices_2026.sqlite3"
    month = HistoryPricePartition(path, 2026, 9, sqlite_policy=SQLitePolicyFixture())
    month.save_revisions(
        (HistoryRevision(2, "main", BuildCodeDownload("600001", (date(2026, 9, 11),)).batch.cells[0], None, None, None),)
    )
    with pytest.raises(HistoryPricePartitionError):
        HistoryPricePartition.verify(path, snapshot.partitions[0], sqlite_policy=SQLitePolicyFixture())
    month.seal(2)
    HistoryPricePartition.verify(path, snapshot.partitions[0], sqlite_policy=SQLitePolicyFixture())
    assert (
        len(tuple(month.iter_training_rows(days[0], days[-1], snapshot_sequence=snapshot.partitions[0].sequence))) == 6
    )
    with SQLiteSession(path) as connection, SQLiteTransaction(connection):
        connection.run(
            "UPDATE daily_price_revision SET content_hash=? WHERE code='600001' AND trade_date=?",
            (bytes(32), EncodeDate(days[0])),
        )
    with pytest.raises(HistoryPricePartitionError):
        HistoryPricePartition.verify(path, snapshot.partitions[0], sqlite_policy=SQLitePolicyFixture())


def test_old_database_format_is_rejected_without_conversion(tmp_path):
    path = tmp_path / "catalog.sqlite3"
    with SQLiteSession(path) as connection, SQLiteTransaction(connection):
        connection.run("CREATE TABLE metadata(singleton INTEGER PRIMARY KEY,schema_identity TEXT)")
        connection.run("INSERT INTO metadata VALUES(1,'history_control')")
    result = RunHistoryFixture(
        BuildHistoryConfiguration(tmp_path),
        FakeSupplier((date(2026, 9, 8), date(2026, 9, 9), date(2026, 9, 10))),
        clock=lambda: NOW,
    )
    assert result.state == "failed"
    with SQLiteSession(path) as connection, SQLiteTransaction(connection):
        assert tuple(connection.run("SELECT schema_identity FROM metadata").fetchone()) == ("history_control",)


def test_cross_year_interruption_only_requests_missing_dates_and_five_anchors(tmp_path, monkeypatch):
    days = tuple(date(2025, 12, 1) + timedelta(days=i) for i in range(35))
    supplier = FakeSupplier(days)
    config = HistorySyncConfiguration(
        tmp_path, sessions=35, reread_sessions=5, minimum_free_bytes=0, reference_root=(tmp_path).parent / "reference"
    )
    original = HistoryPriceWriteSession.save_revision_batches

    def interrupt_september(self, revisions, **kwargs):
        values = tuple(revisions)
        if values and values[0].trade_date.year == 2026:
            raise KeyboardInterrupt
        return original(self, values, **kwargs)

    monkeypatch.setattr(HistoryPriceWriteSession, "save_revision_batches", interrupt_september)
    assert RunHistoryFixture(config, supplier, clock=lambda: NOW).state == "cancelled"
    monkeypatch.setattr(HistoryPriceWriteSession, "save_revision_batches", original)
    supplier.calls.clear()
    resumed = RunHistoryFixture(config, supplier, clock=lambda: NOW)
    assert resumed.state == "completed", resumed.reason
    assert len(supplier.calls) == 2
    assert all(dates == days[-9:] for _, dates in supplier.calls)
    assert len(HistorySnapshotReader(tmp_path, sqlite_policy=SQLitePolicyFixture()).read_day(days[0], ReadHistorySnapshot(tmp_path))) == 2


def test_resume_advances_old_cutoff_and_publishes_only_latest_snapshot(tmp_path, monkeypatch):
    targets = []
    publications = []

    class Dated(FakeSupplier):
        def load_context(self, as_of, sessions):
            targets.append(as_of)
            context = super().load_context(as_of, sessions)
            dates = tuple(day for day in self.dates if day <= as_of)[-sessions:]
            return replace(context, calendar=BaoStockCalendar(dates))

    days = tuple(date(2026, 9, 1) + timedelta(days=i) for i in range(10))
    supplier = Dated(days)
    config = HistorySyncConfiguration(
        tmp_path, sessions=3, reread_sessions=2, minimum_free_bytes=0, reference_root=(tmp_path).parent / "reference"
    )
    original = history_sync_module.PublishHistorySnapshot

    def fail(*args):
        raise OSError("interrupted_publication")

    monkeypatch.setattr(history_sync_module, "PublishHistorySnapshot", fail)
    assert RunHistoryFixture(config, supplier, clock=lambda: NOW.replace(day=4)).state == "failed"

    def publish(control, publication):
        publications.append(publication.snapshot)
        original(control, publication)

    monkeypatch.setattr(history_sync_module, "PublishHistorySnapshot", publish)
    supplier.calls.clear()
    targets.clear()
    result = RunHistoryFixture(config, supplier, clock=lambda: NOW + timedelta(days=1))
    assert result.state == "completed", result.reason
    expected_cutoff = days[-1]
    assert result.data_cutoff == expected_cutoff
    assert len(supplier.calls) == 2
    assert all(dates == days[-3:] for _, dates in supplier.calls)
    assert targets == [expected_cutoff]
    assert [(snapshot.sequence, snapshot.data_cutoff) for snapshot in publications] == [(1, expected_cutoff)]


@pytest.mark.parametrize("existing_snapshot", [False, True])
@pytest.mark.parametrize("interrupt_after_advance", [False, True])
def test_cross_day_resume_merges_unfinished_and_new_dates_with_durable_reuse(
    tmp_path, monkeypatch, existing_snapshot, interrupt_after_advance
):
    days = tuple(date(2026, 9, 1) + timedelta(days=i) for i in range(10))
    config = replace(BuildHistoryConfiguration(tmp_path), sessions=8, history_workers=1)
    resumed_at = NOW + timedelta(days=1)
    targets, publications, sealed = [], [], []

    class Dated(FakeSupplier):
        def load_context(self, as_of, sessions):
            targets.append(as_of)
            return super().load_context(as_of, sessions)

    supplier = Dated(days[:8])
    old = old_rows = None
    reader = HistorySnapshotReader(tmp_path, sqlite_policy=SQLitePolicyFixture())
    if existing_snapshot:
        assert RunHistoryFixture(config, supplier, clock=lambda: NOW.replace(day=9)).state == "completed"
        old = ReadHistorySnapshot(tmp_path)
        old_rows = reader.read_day(days[7], old)
        supplier.dates = days[:9]
    original_finish = HistoryDownloadIndex.finish

    def interrupt_after_confirmation(index, completions):
        original_finish(index, completions)
        raise KeyboardInterrupt

    monkeypatch.setattr(HistoryDownloadIndex, "finish", interrupt_after_confirmation)
    stopped = RunHistoryFixture(
        config, supplier, clock=lambda: NOW.replace(day=10 if existing_snapshot else 9),
        write_tuning=HistoryWriteTuning(1, 8, max_codes=1, max_cells=8),
    )
    assert stopped.state == "cancelled"
    index = HistoryDownloadIndex(tmp_path / "catalog.sqlite3", sqlite_policy=SQLitePolicyFixture())
    pending = index.pending(old.sequence if old else 0)
    assert pending is not None
    assert [task.tencent_done for task in index.tasks()] == [True, False]
    monkeypatch.setattr(HistoryDownloadIndex, "finish", original_finish)
    supplier.dates = days
    supplier.calls.clear()
    targets.clear()
    original_download = DownloadHistoryUseCase._download
    if interrupt_after_advance:
        def stop_before_download(*args):
            raise KeyboardInterrupt

        monkeypatch.setattr(DownloadHistoryUseCase, "_download", stop_before_download)
        assert RunHistoryFixture(config, supplier, clock=lambda: resumed_at).state == "cancelled"
        advanced = index.pending(old.sequence if old else 0)
        assert advanced is not None and advanced.sequence == pending.sequence and advanced.cutoff == days[-1]
        assert not supplier.calls
        monkeypatch.setattr(DownloadHistoryUseCase, "_download", original_download)
        targets.clear()
    original_publish = history_sync_module.PublishHistorySnapshot
    original_seal = history_sync_module.HistoryDirectPrices.publishable_partitions

    def publish(control, publication):
        publications.append(publication.snapshot)
        original_publish(control, publication)

    def seal(
        prices,
        dates,
        progress,
        *,
        exact_month_ranges=False,
        fingerprint_before_statistics=False,
    ):
        sealed.append(dates)
        return original_seal(
            prices, dates, progress,
            exact_month_ranges=exact_month_ranges,
            fingerprint_before_statistics=fingerprint_before_statistics,
        )

    monkeypatch.setattr(history_sync_module, "PublishHistorySnapshot", publish)
    monkeypatch.setattr(history_sync_module.HistoryDirectPrices, "publishable_partitions", seal)
    result = RunHistoryFixture(config, supplier, clock=lambda: resumed_at)
    assert result.state == "completed" and result.unresolved_price_cells == 0, result.reason
    assert targets == [days[-1]]
    assert len(sealed) == 1 and len(publications) == 1
    assert publications[0].sequence == pending.sequence
    assert publications[0].data_cutoff == days[-1]
    assert len(supplier.calls) == 2
    requested = dict(supplier.calls)
    if existing_snapshot:
        assert requested == {"600001": days[7:], "600002": days[6:]}
        assert ReadHistorySnapshot(tmp_path).sequence == old.sequence + 1
        assert reader.read_day(days[7], old) == old_rows
    else:
        assert requested == {"600001": days[6:], "600002": days[2:]}
    assert len(reader.read_day(days[-1], ReadHistorySnapshot(tmp_path))) == 2
    supplier.calls.clear()
    assert RunHistoryFixture(config, supplier, clock=lambda: resumed_at).state == "already_current"
    assert not supplier.calls


def test_cross_day_resume_repairs_old_price_gap_and_new_day_in_one_request(tmp_path, monkeypatch):
    days = tuple(date(2026, 9, 6) + timedelta(days=i) for i in range(6))
    config = replace(BuildHistoryConfiguration(tmp_path), sessions=5)

    class Partial(FakeSupplier):
        def fetch_tencent_window(self, security, dates):
            window = super().fetch_tencent_window(security, dates)
            if security.code == "600001":
                return replace(window, cells=(*window.cells[:-1], replace(window.cells[-1], status="qfq_missing", qfq=None)))
            return window

    publish = history_sync_module.PublishHistorySnapshot

    def fail(*args):
        raise OSError("interrupted_publication")

    monkeypatch.setattr(history_sync_module, "PublishHistorySnapshot", fail)
    assert RunHistoryFixture(config, Partial(days[:5]), clock=lambda: NOW).state == "failed"
    index = HistoryDownloadIndex(tmp_path / "catalog.sqlite3", sqlite_policy=SQLitePolicyFixture())
    assert index.gaps_by_code() == {"600001": (days[4],)}
    monkeypatch.setattr(history_sync_module, "PublishHistorySnapshot", publish)
    supplier = FakeSupplier(days)
    result = RunHistoryFixture(config, supplier, clock=lambda: NOW + timedelta(days=1))
    assert result.state == "completed" and result.unresolved_price_cells == 0, result.reason
    assert dict(supplier.calls) == {"600001": days[3:], "600002": days[3:]}
    assert len(supplier.calls) == 2
    assert ReadHistorySnapshot(tmp_path).sequence == 1
    assert index.gaps_by_code() == {}


def test_same_cutoff_rejects_wider_pending_window_before_price_download(tmp_path, monkeypatch):
    days = tuple(date(2026, 9, day) for day in (6, 7, 8, 9))
    prices = Prices()
    router = BuildHistoryRouter(Baseline(days), prices)
    config = BuildHistoryConfiguration(tmp_path)
    begin = HistoryDownloadIndex.begin

    def interrupt(index, batch, tasks):
        begin(index, batch, tasks)
        raise KeyboardInterrupt

    with monkeypatch.context() as patch:
        patch.setattr(HistoryDownloadIndex, "begin", interrupt)
        assert RunHistoryFixture(replace(config, sessions=4), router, clock=lambda: NOW).state == "cancelled"
    index = HistoryDownloadIndex(tmp_path / "catalog.sqlite3", sqlite_policy=SQLitePolicyFixture())
    pending, tasks = index.pending(0), index.tasks()
    assert pending is not None and tasks and all(task.dates == days for task in tasks)
    result = RunHistoryFixture(config, router, clock=lambda: NOW)
    assert result.reason == "history_resume_calendar_changed" and not prices.calls
    assert index.pending(0) == pending and index.tasks() == tasks


def test_cross_day_resume_rejects_changed_overlap_calendar_without_rebinding(tmp_path, monkeypatch):
    days = (date(2026, 9, 8), date(2026, 9, 9), date(2026, 9, 10))

    def fail(*args):
        raise OSError("interrupted_publication")

    monkeypatch.setattr(history_sync_module, "PublishHistorySnapshot", fail)
    config = BuildHistoryConfiguration(tmp_path)
    assert RunHistoryFixture(config, FakeSupplier(days), clock=lambda: NOW).state == "failed"
    index = HistoryDownloadIndex(tmp_path / "catalog.sqlite3", sqlite_policy=SQLitePolicyFixture())
    pending, tasks = index.pending(0), index.tasks()
    supplier = FakeSupplier((days[0], days[2], date(2026, 9, 11)))
    result = RunHistoryFixture(config, supplier, clock=lambda: NOW + timedelta(days=1))
    assert result.reason == "history_resume_calendar_changed"
    assert not supplier.calls
    assert index.pending(0) == pending and index.tasks() == tasks


def test_missing_control_with_existing_month_prices_requires_rebuild(tmp_path):
    path = tmp_path / "prices_2026.sqlite3"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"existing prices")
    supplier = FakeSupplier((date(2026, 9, 8), date(2026, 9, 9), date(2026, 9, 10)))
    result = RunHistoryFixture(BuildHistoryConfiguration(tmp_path), supplier, clock=lambda: NOW)
    assert result.reason == "history_format_requires_rebuild"
    assert not supplier.calls
    assert path.read_bytes() == b"existing prices"


def test_changed_reference_keeps_old_snapshot_readable_without_price_requests(tmp_path):
    days = (date(2026, 9, 8), date(2026, 9, 9), date(2026, 9, 10))
    supplier = FakeSupplier(days, industry="old_industry")
    assert RunHistoryFixture(BuildHistoryConfiguration(tmp_path), supplier, clock=lambda: NOW).state == "completed"
    old = ReadHistorySnapshot(tmp_path)
    reader = HistorySnapshotReader(tmp_path, sqlite_policy=SQLitePolicyFixture())
    previous = reader.read_day(days[-1], old)
    supplier.industry = "new_industry"
    supplier.calls.clear()
    assert RunHistoryFixture(BuildHistoryConfiguration(tmp_path), supplier, clock=lambda: NOW).state == "completed"
    current = ReadHistorySnapshot(tmp_path)
    assert not supplier.calls
    assert old.partitions == current.partitions
    assert HistorySnapshotReader(tmp_path, sqlite_policy=SQLitePolicyFixture()).read_day(days[-1], old) == previous
    assert reader.read_day(days[-1], current) != previous


@pytest.mark.parametrize("change", ("clear_to_unknown", "unknown_to_clear", "checked_on", "industry", "calendar"))
def test_same_cutoff_resume_checks_full_reference_before_first_publication(tmp_path, monkeypatch, change):
    days = tuple(date(2026, 9, day) for day in (9, 10, 11))
    saturday = NOW.replace(day=12)
    # A new observation day reaches history's own same-cutoff calendar check.
    # On the same day reference publication already rejects conflicting dates.
    resumed_at = saturday if change == "industry" else saturday + timedelta(days=1)

    class WeekendSupplier(FakeSupplier):
        def load_context(self, as_of, sessions):
            context = super().load_context(as_of, sessions)
            checked_on = as_of + timedelta(days=1)
            unknown = (change == "clear_to_unknown" and checked_on > saturday.date()) or (
                change == "unknown_to_clear" and checked_on == saturday.date()
            )
            evidence = tuple(replace(item, checked_on=checked_on, status="unknown" if unknown and item.code == "600001" else "clear")
                             for item in context.st_evidence)
            return replace(context, st_evidence=evidence)

    def interrupt(*args):
        raise OSError("interrupted_publication")

    config = BuildHistoryConfiguration(tmp_path)
    supplier = WeekendSupplier(days, industry="original")
    with monkeypatch.context() as patch:
        patch.setattr(history_sync_module, "PublishHistorySnapshot", interrupt)
        assert RunHistoryFixture(config, supplier, clock=lambda: saturday).reason == "interrupted_publication"
    index = HistoryDownloadIndex(tmp_path / "catalog.sqlite3", sqlite_policy=SQLitePolicyFixture())
    pending, tasks = index.pending(0), index.tasks()
    assert pending is not None and len(tasks) == 2 and all(task.tencent_done for task in tasks)
    supplier.calls.clear()
    if change == "industry":
        supplier.industry = "revised"
    if change == "calendar":
        supplier.dates = (date(2026, 9, 8), *days[1:])
    result = RunHistoryFixture(config, supplier, clock=lambda: resumed_at)
    assert not supplier.calls and index.tasks() == tasks
    if change == "calendar":
        assert result.reason == "history_resume_calendar_changed" and index.pending(0) == pending
        assert HistoryControlIndex(tmp_path / "catalog.sqlite3", sqlite_policy=SQLitePolicyFixture()).load_state().published_snapshot is None
        return
    assert result.state == "completed", result.reason
    snapshot = ReadHistorySnapshot(tmp_path)
    assert snapshot.sequence == pending.sequence and snapshot.data_cutoff == pending.cutoff == days[-1]
    assert snapshot.source_identity_hash != pending.source_hash
    reader = HistorySnapshotReader(tmp_path, sqlite_policy=SQLitePolicyFixture())
    bound = reader.reference_index(snapshot).reference
    expected = supplier.load_context(resumed_at.date() - timedelta(days=1), 3)
    assert bound.st_evidence == expected.st_evidence and bound.industry_intervals == expected.industry_intervals
    assert [(row.code, row.is_st) for row in reader.read_day(days[-1], snapshot)] == [
        ("600001", None if change == "clear_to_unknown" else False), ("600002", False),
    ]
    assert RunHistoryFixture(config, supplier, clock=lambda: resumed_at).state == "already_current"
    assert ReadHistorySnapshot(tmp_path) == snapshot and not supplier.calls


@pytest.mark.parametrize(
    ("versions", "renamed"),
    (
        (BaoStockSourceVersions("different", "3.12", ()), False),
        (BaoStockSourceVersions("test", "3.14", ()), False),
        (BaoStockSourceVersions("test", "3.12", (("pandas", "new"),)), False),
        (BaoStockSourceVersions("test", "3.12", ()), True),
        (BaoStockSourceVersions("test", "3.14", (("pandas", "new"),)), True),
    ),
)
def test_pending_batch_rebinds_versions_and_names_without_redownloading(tmp_path, monkeypatch, versions, renamed):
    days = (date(2026, 9, 8), date(2026, 9, 9), date(2026, 9, 10))
    supplier = FakeSupplier(days)
    config = BuildHistoryConfiguration(tmp_path)
    assert RunHistoryFixture(config, supplier, clock=lambda: NOW).state == "completed"
    old = ReadHistorySnapshot(tmp_path)
    reader = HistorySnapshotReader(tmp_path, sqlite_policy=SQLitePolicyFixture())
    old_rows = reader.read_day(days[-1], old)
    supplier.dates = (*days[1:], date(2026, 9, 11))
    original = history_sync_module.PublishHistorySnapshot

    def fail(*args):
        raise OSError("interrupted_publication")

    monkeypatch.setattr(history_sync_module, "PublishHistorySnapshot", fail)
    now = NOW + timedelta(days=1)
    assert RunHistoryFixture(config, supplier, clock=lambda: now).state == "failed"
    index = HistoryDownloadIndex(tmp_path / "catalog.sqlite3", sqlite_policy=SQLitePolicyFixture())
    pending = index.pending(old.sequence)
    tasks = index.tasks()

    class Changed(FakeSupplier):
        def load_context(self, as_of, sessions):
            context = super().load_context(as_of, sessions)
            universe = tuple(replace(item, name="新简称") for item in context.universe) if renamed else context.universe
            return replace(context, source_versions=versions, universe=universe)

    changed = Changed(supplier.dates)
    # A second interruption after rebinding must leave the active snapshot and tasks intact.
    assert RunHistoryFixture(config, changed, clock=lambda: now).state == "failed"
    rebound = index.pending(old.sequence)
    assert pending is not None and rebound is not None
    assert rebound.sequence == pending.sequence and rebound.cutoff == pending.cutoff
    assert rebound != pending
    assert index.tasks() == tasks
    assert ReadHistorySnapshot(tmp_path) == old
    assert reader.read_day(days[-1], old) == old_rows

    monkeypatch.setattr(history_sync_module, "PublishHistorySnapshot", original)
    result = RunHistoryFixture(config, changed, clock=lambda: now)
    assert result.state == "completed", result.reason
    assert result.data_cutoff == supplier.dates[-1]
    assert not changed.calls
    current = ReadHistorySnapshot(tmp_path)
    assert current.source_identity_hash == rebound.source_hash
    state = HistoryControlIndex(tmp_path / "catalog.sqlite3", sqlite_policy=SQLitePolicyFixture()).load_state()
    latest_universe = next(item for item in state.universes if item.content_hash == current.universe_hash)
    if renamed:
        assert all(item.name == "新简称" for item in latest_universe.securities)
    assert len(reader.read_day(supplier.dates[-1], current)) == 2
    assert reader.read_day(days[-1], old) == old_rows
    with pytest.raises(RuntimeError, match="history_download_identity_conflict"):
        index.rebind_context(rebound, pending)


def test_changed_environment_resumes_only_unconfirmed_stock(tmp_path, monkeypatch):
    days = (date(2026, 9, 8), date(2026, 9, 9), date(2026, 9, 10))
    config = replace(BuildHistoryConfiguration(tmp_path), history_workers=1)
    original_finish = HistoryDownloadIndex.finish

    def interrupt_after_confirmation(self, completions):
        original_finish(self, completions)
        raise KeyboardInterrupt

    monkeypatch.setattr(HistoryDownloadIndex, "finish", interrupt_after_confirmation)
    tuning = HistoryWriteTuning(1, 3, max_codes=1, max_cells=3)
    result = RunHistoryFixture(config, FakeSupplier(days), clock=lambda: NOW, write_tuning=tuning)
    assert result.state == "cancelled"
    index = HistoryDownloadIndex(tmp_path / "catalog.sqlite3", sqlite_policy=SQLitePolicyFixture())
    assert [task.tencent_done for task in index.tasks()] == [True, False]
    previous = index.pending(0)
    tasks = index.tasks()
    monkeypatch.setattr(HistoryDownloadIndex, "finish", original_finish)

    class Changed(FakeSupplier):
        def load_context(self, as_of, sessions):
            context = super().load_context(as_of, sessions)
            return replace(
                context,
                source_versions=BaoStockSourceVersions("test", "3.14", ()),
                universe=tuple(replace(item, name="新简称") for item in context.universe),
            )

    supplier = Changed(days)
    original_rebind = HistoryDownloadIndex.rebind_context

    def interrupted_rebind(self, before, after):
        raise OSError("interrupted_before_rebind")

    monkeypatch.setattr(HistoryDownloadIndex, "rebind_context", interrupted_rebind)
    assert RunHistoryFixture(config, supplier, clock=lambda: NOW).state == "failed"
    assert index.pending(0) == previous and index.tasks() == tasks
    assert not supplier.calls
    monkeypatch.setattr(HistoryDownloadIndex, "rebind_context", original_rebind)
    result = RunHistoryFixture(config, supplier, clock=lambda: NOW)
    assert result.state == "completed", result.reason
    assert supplier.calls == [("600002", days)]
    assert len(HistorySnapshotReader(tmp_path, sqlite_policy=SQLitePolicyFixture()).read_day(days[-1], ReadHistorySnapshot(tmp_path))) == 2


@pytest.mark.parametrize(
    ("change", "reason"),
    (
        ("calendar", "reference_calendar_conflict"),
        ("board", "history_resume_security_changed"),
        ("listed_on", "history_resume_security_changed"),
        ("delisted_on", "history_resume_security_changed"),
        ("name", "history_resume_st_conflict"),
    ),
)
def test_pending_batch_still_rejects_changed_dates_or_securities(tmp_path, monkeypatch, change, reason):
    days = (date(2026, 9, 8), date(2026, 9, 9), date(2026, 9, 10))

    def fail(*args):
        raise OSError("interrupted_publication")

    monkeypatch.setattr(history_sync_module, "PublishHistorySnapshot", fail)
    assert RunHistoryFixture(BuildHistoryConfiguration(tmp_path), FakeSupplier(days), clock=lambda: NOW).state == "failed"
    index = HistoryDownloadIndex(tmp_path / "catalog.sqlite3", sqlite_policy=SQLitePolicyFixture())
    pending, tasks = index.pending(0), index.tasks()

    class Changed(FakeSupplier):
        def load_context(self, as_of, sessions):
            context = super().load_context(as_of, sessions)
            context = replace(context, source_versions=BaoStockSourceVersions("new", "3.14", ()))
            first, second = context.universe
            if change == "calendar":
                return replace(context, calendar=BaoStockCalendar((date(2026, 9, 7), *days[1:])))
            if change == "codes":
                return replace(context, universe=(first,))
            replacements = {
                "name": "*ST风险",
                "board": "star",
                "listed_on": date(2001, 1, 1),
                "delisted_on": date(2026, 9, 9),
            }
            return replace(context, universe=(replace(first, **{change: replacements[change]}), second))

    changed = Changed(days)
    result = RunHistoryFixture(BuildHistoryConfiguration(tmp_path), changed, clock=lambda: NOW)
    assert result.reason == reason
    assert not changed.calls
    assert index.pending(0) == pending and index.tasks() == tasks


@pytest.mark.parametrize("codes", [("600001",), ("600001", "600003")])
def test_pending_population_changes_preserve_progress_and_publish_current_reference(tmp_path, monkeypatch, codes):
    days = (date(2026, 9, 8), date(2026, 9, 9), date(2026, 9, 10))
    publish = history_sync_module.PublishHistorySnapshot

    def fail(*args):
        raise OSError("interrupted_publication")

    monkeypatch.setattr(history_sync_module, "PublishHistorySnapshot", fail)
    assert RunHistoryFixture(BuildHistoryConfiguration(tmp_path), FakeSupplier(days), clock=lambda: NOW).state == "failed"
    monkeypatch.setattr(history_sync_module, "PublishHistorySnapshot", publish)

    class Changed(FakeSupplier):
        def load_context(self, as_of, sessions):
            securities = tuple(ListedSecurity(code, code, "main", date(2000, 1, 1), None, "test") for code in codes)
            return super().load_context(as_of, sessions, universe=securities)

    index = HistoryDownloadIndex(tmp_path / "catalog.sqlite3", sqlite_policy=SQLitePolicyFixture())
    supplier = Changed(days)
    progress = ProgressRecorder()
    result = RunHistoryFixture(BuildHistoryConfiguration(tmp_path), supplier, clock=lambda: NOW, progress=progress)
    assert result.state == "completed", result.reason
    assert supplier.calls == ([("600003", days)] if "600003" in codes else [])
    assert {task.code for task in index.tasks()} == {"600001", "600002", *codes}
    assert {task.code for task in index.tasks(codes=frozenset(codes))} == set(codes)
    summaries = [item.tencent_summary for item in progress.values if item.tencent_summary is not None]
    assert summaries[-1].processed_codes == len(codes)
    snapshot = ReadHistorySnapshot(tmp_path)
    assert {cell.code for cell in HistorySnapshotReader(tmp_path, sqlite_policy=SQLitePolicyFixture()).read_day(days[-1], snapshot)} == set(codes)




@pytest.mark.parametrize("advance_on_return", (False, True))
def test_retained_success_rejoins_pending_window_after_inactive_days(tmp_path, monkeypatch, advance_on_return):
    days = tuple(date(2026, 9, 6) + timedelta(days=i) for i in range(5))
    config = replace(BuildHistoryConfiguration(tmp_path), history_workers=1)
    publish = history_sync_module.PublishHistorySnapshot

    def interrupted(*args):
        raise OSError("interrupted_publication")

    monkeypatch.setattr(history_sync_module, "PublishHistorySnapshot", interrupted)
    supplier = EligibilitySupplier(days[:3])
    assert RunHistoryFixture(config, supplier, clock=lambda: NOW.replace(day=8)).state == "failed"
    index = HistoryDownloadIndex(tmp_path / "catalog.sqlite3", sqlite_policy=SQLitePolicyFixture())
    retained = index.tasks(codes=frozenset({"600002"}))
    assert retained[0].tencent_done
    supplier.eligible_codes, supplier.dates = ("600001",), days[:4]
    assert RunHistoryFixture(config, supplier, clock=lambda: NOW.replace(day=9)).state == "failed"
    assert index.tasks(codes=frozenset({"600002"})) == retained
    monkeypatch.setattr(history_sync_module, "PublishHistorySnapshot", publish)
    supplier.eligible_codes = ("600001", "600002")
    if advance_on_return:
        supplier.dates = days
    supplier.calls.clear()
    result = RunHistoryFixture(config, supplier, clock=lambda: NOW)
    assert result.state == "completed", result.reason
    expected_dates = supplier.dates[-3:]
    assert ("600002", expected_dates) in supplier.calls
    reader = HistorySnapshotReader(tmp_path, sqlite_policy=SQLitePolicyFixture())
    assert [row.cell.trade_date for day in expected_dates for row in reader.read_day(day, ReadHistorySnapshot(tmp_path))
            if row.code == "600002"] == list(expected_dates)
