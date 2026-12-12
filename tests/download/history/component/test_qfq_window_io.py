from __future__ import annotations

import sqlite3
import time
from dataclasses import replace
from datetime import datetime

import pytest

from tests.helpers.download.history.qfq_windows import DatabaseFingerprints, QfqUpdater, SHANGHAI, Supplier
from tests.helpers.download.qfq import DAYS, PublishWindows, QFQ_CONFIGURATION, QfqWindowFixture
from tests.helpers.shared.configuration import SqlitePolicyFixture
from trader.download.application.update_qfq import QfqPairPublicationError, QfqWriterDrainError, UpdateQfqWindows
from trader.download.infra.qfq_sqlite import SQLiteQfqWindowCache
from trader.infra.shutdown import ShutdownBudget
from trader.infra.sqlite_connection import SqliteSession, SqliteTransaction


def test_shared_pair_and_checkpoint_commit_once_and_noop_preserves_bytes(tmp_path):
    primary = SQLiteQfqWindowCache(tmp_path / "daily_window.sqlite3", "v2", sqlite_policy=SqlitePolicyFixture())
    peer = SQLiteQfqWindowCache(primary.path, "v3", sqlite_policy=SqlitePolicyFixture())
    windows = (QfqWindowFixture(days=DAYS[-251:]), QfqWindowFixture("300001", days=DAYS[-251:]))
    changed, rows = primary.replace_paired_windows(
        peer, windows, "fixture", QFQ_CONFIGURATION, calendar=DAYS[-251:], completed_day=DAYS[-1]
    )
    assert changed == ("daily_window.sqlite3",) and rows == 502
    assert len(primary.read_code("600001").cells) == 251
    assert len(peer.read_code("600001").cells) == 61
    assert primary.completed(DAYS[-1], "600001", "fixture")
    assert not primary.completed(DAYS[-1], "600001", "other")
    assert len(tuple(tmp_path.glob("*.sqlite3"))) == 1
    before = DatabaseFingerprints(tmp_path)
    assert primary.replace_paired_windows(
        peer, windows, "fixture", QFQ_CONFIGURATION, calendar=DAYS[-251:], completed_day=DAYS[-1]
    ) == (
        (),
        0,
    )
    assert DatabaseFingerprints(tmp_path) == before


@pytest.mark.parametrize("broken_report", (False, True))
def test_qfq_cancelled_writer_keeps_deferred_publication_pending(tmp_path, monkeypatch, broken_report):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event

    entered, release = Event(), Event()
    entered_at = []
    sealing, finish_sealing = Event(), Event()
    original = SQLiteQfqWindowCache.replace_paired_windows
    publish = SQLiteQfqWindowCache.publish_file

    def blocked_write(cache, *args, **kwargs):
        result = original(cache, *args, **kwargs)
        entered_at.append(time.monotonic())
        entered.set()
        assert release.wait(5)
        return result

    def blocked_publish(cache):
        if entered.is_set():
            sealing.set()
            assert finish_sealing.wait(5)
        return publish(cache)

    monkeypatch.setattr(SQLiteQfqWindowCache, "replace_paired_windows", blocked_write)
    monkeypatch.setattr(SQLiteQfqWindowCache, "publish_file", blocked_publish)
    network, writer = ThreadPoolExecutor(max_workers=1), ThreadPoolExecutor(max_workers=1)

    def report(_message):
        if broken_report and entered.is_set():
            raise OSError("controlled report failure")

    updater = replace(
        QfqUpdater(tmp_path, Supplier()), worker_pool=network, writer_pool=writer,
        cancel_requested=entered.is_set, shutdown=ShutdownBudget(0.05), report=report,
    )
    observed = datetime.combine(DAYS[-1], datetime.min.time(), tzinfo=SHANGHAI).replace(hour=16)
    try:
        with pytest.raises(QfqWriterDrainError) as failure:
            updater.execute(observed)
        assert entered.is_set()
        assert time.monotonic() - entered_at[0] < 2
        assert not failure.value.pending.done()
        release.set()
        assert sealing.wait(5)
        assert not failure.value.pending.done()
        finish_sealing.set()
        failure.value.pending.result(timeout=5)
    finally:
        release.set()
        finish_sealing.set()
        writer.shutdown(wait=True)
        network.shutdown(wait=True)
    updater.v2.verify_integrity()
    assert updater.v2.read_code("600001").cells


def test_batch_iteration_opens_once_per_32_codes_and_closes_before_yield(tmp_path, monkeypatch):
    from trader.download.infra import qfq_sqlite as module

    primary = SQLiteQfqWindowCache(tmp_path / "daily_window.sqlite3", "v2", sqlite_policy=SqlitePolicyFixture())
    windows = tuple(QfqWindowFixture(f"600{number:03d}", days=DAYS[-5:]) for number in range(65))
    PublishWindows(primary, windows, "fixture")
    manifest = primary.manifest()
    assert manifest is not None
    opened = []
    original = module.OpenSqliteConnection

    def connect(*args, **kwargs):
        connection = original(*args, **kwargs)
        opened.append(connection)
        return connection

    monkeypatch.setattr(module, "OpenSqliteConnection", connect)
    iterator = primary.iter_windows(manifest, sessions=5)
    assert next(iterator) == windows[0]
    assert len(opened) == 1
    with pytest.raises(sqlite3.ProgrammingError, match="closed"):
        opened[0].run("SELECT 1")
    iterator.close()
    opened.clear()
    assert tuple(primary.iter_windows(manifest, sessions=5)) == windows
    assert len(opened) == 3
    for connection in opened:
        with pytest.raises(sqlite3.ProgrammingError, match="closed"):
            connection.run("SELECT 1")


def test_pair_failure_rolls_back_prices_both_identities_and_checkpoint(tmp_path, monkeypatch):
    from trader.infra.sqlite_connection import SqliteConnection

    primary = SQLiteQfqWindowCache(tmp_path / "daily_window.sqlite3", "v2", sqlite_policy=SqlitePolicyFixture())
    peer = SQLiteQfqWindowCache(primary.path, "v3", sqlite_policy=SqlitePolicyFixture())
    PublishWindows(primary, (QfqWindowFixture(),), "old")
    original = SqliteConnection.run

    def fail(self, sql, parameters=()):
        if sql.startswith("INSERT OR REPLACE INTO window_binding") and parameters[0] == "v3":
            raise sqlite3.OperationalError("fixture interrupted")
        return original(self, sql, parameters)

    monkeypatch.setattr(SqliteConnection, "run", fail)
    with pytest.raises(QfqPairPublicationError) as error:
        primary.replace_paired_windows(
            peer,
            (QfqWindowFixture(days=DAYS[-251:], price=12.0),),
            "new",
            QFQ_CONFIGURATION,
            calendar=DAYS[-251:],
            completed_day=DAYS[-1],
        )
    assert error.value.codes == () and error.value.rows == 0
    assert primary.source_identity("600001") == peer.source_identity("600001") == "old"
    assert primary.read_code("600001").cells[-1].qfq.close_price == 10.0
    assert not primary.completed(DAYS[-1], "600001", "new")


def test_sparse_windows_use_market_calendar_not_last_traded_rows(tmp_path):
    primary = SQLiteQfqWindowCache(tmp_path / "daily_window.sqlite3", "v2", sqlite_policy=SqlitePolicyFixture())
    peer = SQLiteQfqWindowCache(primary.path, "v3", sqlite_policy=SqlitePolicyFixture())
    window = QfqWindowFixture(days=tuple(day for index, day in enumerate(DAYS[-251:]) if index % 3 == 0))
    primary.replace_paired_windows(
        peer, (window,), "fixture", QFQ_CONFIGURATION, calendar=DAYS[-251:], completed_day=DAYS[-1]
    )
    assert peer.read_code("600001").cells == tuple(cell for cell in window.cells if cell.trade_date >= DAYS[-61])
    assert len(peer.read_code("600001").cells) < 61


@pytest.mark.parametrize("code", ("123", "../000001", "ABCDEF"))
def test_invalid_code_creates_no_database(tmp_path, code):
    cache = SQLiteQfqWindowCache(tmp_path / "daily_window.sqlite3", "v2", sqlite_policy=SqlitePolicyFixture())
    with pytest.raises(ValueError):
        cache.read_code(code)
    assert not cache.path.exists()


@pytest.mark.parametrize("corrupt_price", (999, b"invalid"))
def test_corrupt_prices_fail_closed(tmp_path, corrupt_price):
    cache = SQLiteQfqWindowCache(tmp_path / "daily_window.sqlite3", "v2", sqlite_policy=SqlitePolicyFixture())
    PublishWindows(cache, (QfqWindowFixture(),), "fixture")
    with SqliteSession(cache.path) as connection, SqliteTransaction(connection):
        connection.run("UPDATE daily_price SET qfq_close=? WHERE code='600001'", (corrupt_price,))
    with pytest.raises(RuntimeError, match="checksum_mismatch"):
        cache.read_code("600001")


@pytest.mark.parametrize("bound_publication", (False, True))
def test_projection_decode_releases_reader_before_concurrent_commit(tmp_path, monkeypatch, bound_publication):
    import threading
    from concurrent.futures import ThreadPoolExecutor

    from trader.download.infra import qfq_sqlite as module

    primary = SQLiteQfqWindowCache(tmp_path / "daily_window.sqlite3", "v2", sqlite_policy=SqlitePolicyFixture())
    peer = SQLiteQfqWindowCache(primary.path, "v3", sqlite_policy=SqlitePolicyFixture())
    PublishWindows(primary, (QfqWindowFixture(),), "old")
    manifest = primary.manifest()
    assert manifest is not None
    started, release = threading.Event(), threading.Event()
    decode = module.PriceCellFromColumns

    def blocked(*args):
        if not started.is_set():
            started.set()
            assert release.wait(10)
        return decode(*args)

    monkeypatch.setattr(module, "PriceCellFromColumns", blocked)
    with ThreadPoolExecutor(max_workers=2) as pool:
        reading = (
            pool.submit(primary.read_windows, manifest, ("600001",), sessions=251)
            if bound_publication
            else pool.submit(primary.read_code, "600001")
        )
        assert started.wait(3)
        publishing = pool.submit(
            primary.replace_paired_windows,
            peer,
            (QfqWindowFixture(days=DAYS[-251:], price=12.0),),
            "new",
            QFQ_CONFIGURATION,
            calendar=DAYS[-251:],
            completed_day=DAYS[-1],
        )
        try:
            assert publishing.result(timeout=4)[1] == 251
        finally:
            release.set()
        if bound_publication:
            with pytest.raises(RuntimeError, match="qfq_publication_changed"):
                reading.result(timeout=5)
        else:
            assert reading.result(timeout=5).cells[-1].qfq.close_price == 10.0
    assert primary.read_code("600001").cells[-1].qfq.close_price == 12.0


def test_non_default_configuration_controls_supplier_and_both_published_windows(tmp_path) -> None:
    configuration = replace(QFQ_CONFIGURATION, v2_sessions=200, v3_sessions=50)
    supplier = Supplier(requested_sessions=200)
    updater = UpdateQfqWindows(
        SQLiteQfqWindowCache(tmp_path / "daily_window.sqlite3", "v2", sqlite_policy=SqlitePolicyFixture()),
        SQLiteQfqWindowCache(tmp_path / "daily_window.sqlite3", "v3", sqlite_policy=SqlitePolicyFixture()),
        supplier,
        lambda: False,
        lambda _message: None,
        configuration,
    )

    result = updater.execute(
        datetime.combine(DAYS[-1], datetime.min.time(), tzinfo=SHANGHAI).replace(hour=16)
    )

    assert result.completed_codes == 1
    assert supplier.calls == [("600001", DAYS[-200:])]
    assert len(updater.v2.read_code("600001").cells) == 200
    assert len(updater.v3.read_code("600001").cells) == 50
    v2_manifest = updater.v2.manifest()
    v3_manifest = updater.v3.manifest()
    assert v2_manifest is not None and len(v2_manifest.calendar_dates) == 200
    assert v3_manifest is not None and len(v3_manifest.calendar_dates) == 50


@pytest.mark.parametrize("cancel_during_write", (False, True))
def test_network_continues_while_writer_is_busy_and_shutdown_waits_for_commit(
    tmp_path, monkeypatch, cancel_during_write
):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event

    from trader.infra.workers import BoundedExecutor

    writing, release, downloaded, cancelled = Event(), Event(), Event(), Event()

    class RollingSupplier(Supplier):
        def fetch_window(self, security, dates):
            result = super().fetch_window(security, dates)
            if len(self.calls) >= 24:
                downloaded.set()
            return result

    supplier = RollingSupplier(codes=tuple(str(600001 + index) for index in range(40)))
    updater = QfqUpdater(tmp_path, supplier)
    commit = updater.v2.replace_paired_windows

    def blocked_commit(*args, **kwargs):
        writing.set()
        assert release.wait(10)
        return commit(*args, **kwargs)

    monkeypatch.setattr(updater.v2, "replace_paired_windows", blocked_commit)
    network = BoundedExecutor(worker_count=8, queue_capacity=0, thread_name_prefix="test-qfq-network")
    writer = BoundedExecutor(worker_count=1, queue_capacity=0, thread_name_prefix="test-qfq-writer")
    network.start()
    writer.start()
    updater = replace(updater, worker_pool=network, writer_pool=writer, cancel_requested=cancelled.is_set)
    observed = datetime.combine(DAYS[-1], datetime.min.time(), tzinfo=SHANGHAI).replace(hour=16)
    try:
        with ThreadPoolExecutor(max_workers=1) as coordinator:
            future = coordinator.submit(updater.execute, observed)
            try:
                assert writing.wait(5)
                assert downloaded.wait(5)
                assert len(supplier.calls) <= 32
                assert not (tmp_path / ".checkpoint.json").exists()
                if cancel_during_write:
                    cancelled.set()
                assert not future.done()
            finally:
                release.set()
            result = future.result(timeout=10)
            if cancel_during_write:
                assert result.failure_reason == "cancelled"
            else:
                assert result.completed_codes == 40 and not result.needs_retry
    finally:
        release.set()
        assert writer.stop(wait=True, cancel_futures=True).completed
        assert network.stop(wait=True, cancel_futures=True).completed
