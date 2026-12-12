from __future__ import annotations

import json
from dataclasses import replace
from datetime import datetime, timedelta
from types import SimpleNamespace

import pytest

from tests.helpers.download.history.qfq_windows import (
    DatabaseFingerprints,
    PlainFeedback,
    QfqUpdater,
    SHANGHAI,
    Supplier,
)
from tests.helpers.download.qfq import DAYS, PublishWindows, QFQ_CONFIGURATION, QFQ_TENCENT_OPTIONS, QfqWindowFixture
from tests.helpers.shared.configuration import SqlitePolicyFixture
from trader.download.application.update_qfq import UpdateQfqWindows
from trader.download.domain.published_history import PublishedHistoryWindow
from trader.download.domain.qfq_window import QfqUpdateResult, QfqWindowIncompleteError
from trader.download.domain.security_master import ListedSecurity
from trader.download.infra.qfq_sqlite import SQLiteQfqWindowCache
from trader.download.infra.tencent_qfq_supplier import TencentQfqDependencies, TencentQfqSupplier
from trader.infra.sqlite_codec import EncodeDate
from trader.infra.sqlite_connection import SqliteSession, SqliteTransaction


def test_one_serial_fetch_fills_both_profiles_and_restart_skips_completed(tmp_path) -> None:
    supplier = Supplier(codes=("600001", "300001"))
    updater = QfqUpdater(tmp_path, supplier)
    observed = datetime.combine(DAYS[-1], datetime.min.time(), tzinfo=SHANGHAI).replace(hour=16)
    result = updater.execute(observed)
    assert result.completed_codes == 2 and result.pending_codes == 0
    assert len(supplier.calls) == 2
    assert len(updater.v2.read_code("600001").cells) == 251
    assert len(updater.v3.read_code("600001").cells) == 61
    before = DatabaseFingerprints(tmp_path)
    result = QfqUpdater(tmp_path, supplier).execute(observed)
    assert result.skipped_codes == 2 and result.changed_files == ()
    assert len(supplier.calls) == 2
    assert DatabaseFingerprints(tmp_path) == before


def test_302_stock_download_publication_and_restart(tmp_path) -> None:
    class Tencent(Supplier):
        def load_qfq_context(self, as_of, sessions):
            context = super().load_qfq_context(as_of, sessions)
            return replace(context, universe=tuple(replace(security, board="chinext") for security in context.universe))

    supplier = Tencent(codes=("302132",))
    versions = supplier.load_qfq_context(DAYS[-1], 251).source_versions
    expected_source = f"{versions.sdk_version}:{versions.content_hash}"
    logs = []
    updater = replace(QfqUpdater(tmp_path, supplier), report=lambda message: logs.append(PlainFeedback(message)))
    observed = datetime.combine(DAYS[-1], datetime.min.time(), tzinfo=SHANGHAI).replace(hour=16)
    result = updater.execute(observed)
    assert result.completed_codes == 1 and result.pending_codes == 0 and result.failure_reason is None
    assert len(supplier.calls) == 1
    assert any("处理 Tencent下载 | 结果 合格" in line for line in logs)
    assert result.changed_files == ("daily_window.sqlite3",)
    for cache in (updater.v2, updater.v3):
        assert cache.codes() == frozenset({"302132"})
        manifest = cache.manifest()
        assert manifest is not None
        sessions = QFQ_CONFIGURATION.sessions_for(cache.profile)
        assert cache.read_windows(manifest, ("302132",), sessions=sessions) == (
            QfqWindowFixture("302132", DAYS[-sessions:]),
        )
        assert cache.source_identity("302132") == expected_source
    resumed = updater.execute(observed)
    assert resumed.skipped_codes == 1 and resumed.pending_codes == 0 and resumed.changed_files == ()
    assert len(supplier.calls) == 1


@pytest.mark.parametrize("sessions", (33, 251))
def test_tencent_decimal_zero_evidence_is_published_and_reused(tmp_path, sessions) -> None:
    calls = []

    class Http:
        def __enter__(self):
            return self

        def __exit__(self, *_args):
            pass

        def get(self, _url, **kwargs):
            param = kwargs["params"]["param"]
            calls.append(param)
            symbol = param.split(",")[0]
            rows = (
                [[day.isoformat()] for day in DAYS[1:]]
                if symbol == "sh000001"
                else [
                    [day.isoformat(), "10", "10.5", "11", "9.5", "100", {}, "1.2", "20", "0.00", "0.00"]
                    for day in DAYS[-sessions:]
                ]
            )
            # Tencent uses day even for qfq requests when there is no adjustment record.
            return SimpleNamespace(
                text=json.dumps({"code": 0, "data": {symbol: {"day": rows}}}),
                raise_for_status=lambda: None,
                close=lambda: None,
            )

    security = ListedSecurity("688001", "fixture", "star", DAYS[-sessions], None, "fixture")
    supplier = TencentQfqSupplier(
        TencentQfqDependencies(Http, lambda _as_of: (security,), lambda: False),
        QFQ_TENCENT_OPTIONS,
    )
    logs = []
    updater = UpdateQfqWindows(
        SQLiteQfqWindowCache((tmp_path) / "daily_window.sqlite3", "v2", sqlite_policy=SqlitePolicyFixture()),
        SQLiteQfqWindowCache((tmp_path) / "daily_window.sqlite3", "v3", sqlite_policy=SqlitePolicyFixture()),
        supplier,
        lambda: False,
        lambda message: logs.append(PlainFeedback(message)),
        QFQ_CONFIGURATION,
    )
    observed = datetime.combine(DAYS[-1], datetime.min.time(), tzinfo=SHANGHAI).replace(hour=16)
    result = updater.execute(observed)
    assert result.completed_codes == 1 and result.pending_codes == 0
    assert len(updater.v2.read_code(security.code).cells) == sessions
    assert len(updater.v3.read_code(security.code).cells) == min(sessions, 61)
    assert any("合格 1 | 待重试 0" in message for message in logs)
    assert len(calls) == 3
    resumed = updater.execute(observed)
    assert resumed.skipped_codes == 1 and resumed.pending_codes == 0
    assert resumed.changed_files == () and resumed.changed_rows == 0
    assert len(calls) == 4  # Calendar refresh only; completed stock is not downloaded again.


def test_incomplete_supplier_gap_preserves_only_returned_pairs(tmp_path) -> None:
    supplier = Supplier()
    original = supplier.fetch_window

    def incomplete(security, dates):
        window = original(security, dates)
        missing = dates[-2:]
        return PublishedHistoryWindow(
            security.code,
            tuple(
                replace(cell, qfq=None, status="qfq_missing") if cell.trade_date in missing else cell
                for cell in window.cells
            ),
        )

    supplier.fetch_window = incomplete
    logs = []
    updater = UpdateQfqWindows(
        SQLiteQfqWindowCache((tmp_path) / "daily_window.sqlite3", "v2", sqlite_policy=SqlitePolicyFixture()),
        SQLiteQfqWindowCache((tmp_path) / "daily_window.sqlite3", "v3", sqlite_policy=SqlitePolicyFixture()),
        supplier,
        lambda: False,
        lambda message: logs.append(PlainFeedback(message)),
        QFQ_CONFIGURATION,
    )
    observed = datetime.combine(DAYS[-1], datetime.min.time(), tzinfo=SHANGHAI).replace(hour=16)
    result = updater.execute(observed)
    assert result.completed_codes == 0 and result.pending_codes == 1
    assert updater.v2.read_code("600001").cells == ()
    assert updater.v3.read_code("600001").cells == ()
    assert any("结果 待重试" in message for message in logs)


def test_all_tencent_waves_keep_incomplete_stocks_pending_without_fallback(tmp_path) -> None:
    import threading

    from trader.infra.workers import BoundedExecutor

    events = []
    barrier = threading.Barrier(2)

    class Tencent(Supplier):
        def fetch_window(self, security, dates):
            barrier.wait(timeout=3)
            events.append(("tencent", security.code))
            window = super().fetch_window(security, dates)
            if security.code == "600004":
                raise QfqWindowIncompleteError(dates, dates)
            if security.code == "600001":
                return replace(
                    window,
                    cells=(
                        replace(window.cells[0], status="unknown_missing", unadjusted=None, qfq=None),
                        *window.cells[1:],
                    ),
                )
            return window

    logs = []
    supplier = Tencent(codes=("600001", "600002", "600003", "600004"))
    pool = BoundedExecutor(worker_count=2, queue_capacity=0, thread_name_prefix="qfq-recovery-test")
    pool.start()
    try:
        updater = replace(
            QfqUpdater(tmp_path, supplier),
            workers=2,
            worker_pool=pool,
            report=lambda message: logs.append(PlainFeedback(message)),
        )
        observed = datetime.combine(DAYS[-1], datetime.min.time(), tzinfo=SHANGHAI).replace(hour=16)
        result = updater.execute(observed)
        assert result.completed_codes == 2 and result.pending_codes == 2
        assert [event[0] for event in events] == ["tencent"] * 4
        assert sum(" | 股票 " in line and " | 结果 " in line for line in logs) == 4
        assert any("已处理 4/4（100.00%） | 合格 2 | 待重试 2" in line for line in logs)
        for cache in (updater.v2, updater.v3):
            assert cache.codes() == frozenset({"600002", "600003"})
        before = DatabaseFingerprints(tmp_path)
        resumed = updater.execute(observed)
        assert resumed.skipped_codes == 2 and resumed.pending_codes == 2 and resumed.changed_files == ()
        assert len(events) == 6
        assert DatabaseFingerprints(tmp_path) == before
    finally:
        assert pool.stop(wait=True, cancel_futures=True).completed


def test_new_day_retries_incomplete_stock_with_tencent(tmp_path) -> None:
    supplier = Supplier(days=DAYS[:-1], fail=True)
    updater = QfqUpdater(tmp_path, supplier)
    observed = datetime.combine(DAYS[-2], datetime.min.time(), tzinfo=SHANGHAI).replace(hour=16)
    first = updater.execute(observed)
    assert first.completed_codes == 0 and first.pending_codes == 1
    assert updater.v2.read_code("600001").cells == ()
    supplier.fail = False
    supplier.days = DAYS[1:]
    supplier.calls.clear()
    result = updater.execute(observed + timedelta(days=1))
    assert result.completed_codes == 1 and result.pending_codes == 0
    assert supplier.calls == [("600001", DAYS[1:])]
    assert updater.v2.source_identity("600001").startswith("fixture:")
    assert all(cell.qfq.close_price == 10 for cell in updater.v2.read_code("600001").cells)


@pytest.mark.parametrize("conflict", (False, True))
def test_small_tail_exact_overlap_or_bounded_revision_refetch(tmp_path, conflict) -> None:
    supplier = Supplier(conflict=conflict)
    updater = QfqUpdater(tmp_path, supplier)
    context = supplier.load_qfq_context(DAYS[-1], 251)
    source = f"fixture:{context.source_versions.content_hash}"
    PublishWindows(updater.v2, (QfqWindowFixture(days=DAYS[:-1]),), source)
    result = updater.execute(datetime.combine(DAYS[-1], datetime.min.time(), tzinfo=SHANGHAI).replace(hour=16))
    assert result.pending_codes == 0
    assert supplier.calls[0][1] == DAYS[-4:]
    assert len(supplier.calls) == (2 if conflict else 1)
    if conflict:
        assert supplier.calls[1][1] == DAYS[-251:]
    assert tuple(cell.trade_date for cell in updater.v2.read_code("600001").cells) == DAYS[-251:]


def test_same_day_without_checkpoint_only_rechecks_three_overlap_dates(tmp_path) -> None:
    supplier = Supplier()
    updater = QfqUpdater(tmp_path, supplier)
    context = supplier.load_qfq_context(DAYS[-1], 251)
    source = f"fixture:{context.source_versions.content_hash}"
    PublishWindows(updater.v2, (QfqWindowFixture(),), source)
    result = updater.execute(datetime.combine(DAYS[-1], datetime.min.time(), tzinfo=SHANGHAI).replace(hour=16))
    assert result.changed_files == ("daily_window.sqlite3",)  # Completion is committed with the unchanged prices.
    assert result.changed_rows == 0
    assert supplier.calls == [("600001", DAYS[-3:])]


def test_interrupted_between_profiles_does_not_advance_checkpoint_and_retry_repairs(tmp_path, monkeypatch) -> None:
    supplier = Supplier()
    updater = QfqUpdater(tmp_path, supplier)
    from trader.infra.sqlite_connection import SqliteConnection

    write = SqliteConnection.run

    def fail(connection, sql, parameters=()):
        if sql.startswith("INSERT OR REPLACE INTO window_binding") and parameters[0] == "v3":
            raise RuntimeError("interrupted second profile")
        return write(connection, sql, parameters)

    monkeypatch.setattr(SqliteConnection, "run", fail)
    observed = datetime.combine(DAYS[-1], datetime.min.time(), tzinfo=SHANGHAI).replace(hour=16)
    result = updater.execute(observed)
    assert result.pending_codes == 1
    source = f"fixture:{supplier.load_qfq_context(DAYS[-1], 251).source_versions.content_hash}"
    assert not updater.v2.completed(DAYS[-1], "600001", source)
    assert updater.v2.read_code("600001").cells == ()
    assert updater.v3.read_code("600001").cells == ()
    restarted = SQLiteQfqWindowCache(updater.v2.path, "v2", sqlite_policy=SqlitePolicyFixture())
    restarted.verify_integrity()
    assert restarted.manifest() is None
    assert restarted.codes() == frozenset()
    assert restarted.source_identity("600001") is None
    assert restarted.inspect_windows(frozenset({"600001"})).states == ()
    with SqliteSession(restarted.path) as connection:
        assert connection.run("PRAGMA user_version").require_one()[0] == 0
        assert connection.run("SELECT name FROM sqlite_master WHERE type='table'").fetchall() == []
    monkeypatch.setattr(SqliteConnection, "run", write)
    result = updater.execute(observed)
    assert result.pending_codes == 0 and result.completed_codes == 1
    assert len(updater.v3.read_code("600001").cells) == 61
    assert updater.v2.completed(DAYS[-1], "600001", source)


def test_source_migration_ignores_legacy_checkpoint_and_refetches_full_window(tmp_path):
    supplier = Supplier()
    updater = QfqUpdater(tmp_path, supplier)
    PublishWindows(updater.v2, (QfqWindowFixture(),), "history:seed")
    source = f"fixture:{supplier.load_qfq_context(DAYS[-1], 251).source_versions.content_hash}"
    # Even a valid same-day code checkpoint cannot relabel old-source rows.
    with SqliteSession(updater.v2.path) as connection, SqliteTransaction(connection):
        connection.run("INSERT INTO window_completion VALUES(?,?,?)", ("600001", EncodeDate(DAYS[-1]), source))
    updater.v2.publish_file()
    result = updater.execute(datetime.combine(DAYS[-1], datetime.min.time(), tzinfo=SHANGHAI).replace(hour=16))
    assert result.completed_codes == 1 and result.skipped_codes == 0
    assert supplier.calls == [("600001", DAYS[-251:])]
    assert updater.v2.source_identity("600001") == updater.v3.source_identity("600001") == source


def test_latest_day_missing_retries_only_when_the_batch_gap_is_widespread() -> None:
    assert not QfqUpdateResult(DAYS[-1], 4401, latest_missing_codes=44).needs_retry
    assert QfqUpdateResult(DAYS[-1], 4401, latest_missing_codes=45).needs_retry
    assert QfqUpdateResult(DAYS[-1], 100, latest_missing_codes=20).needs_retry
    assert not QfqUpdateResult(DAYS[-1], 100, latest_missing_codes=19).needs_retry
