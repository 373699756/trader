from __future__ import annotations

import sqlite3
import time
from dataclasses import replace
from datetime import date, datetime, timedelta
from pathlib import Path

import pytest

from tests.helpers.download.history.qfq_windows import (
    DatabaseFingerprints,
    IncompleteSupplier,
    PlainFeedback,
    QfqReference,
    QfqUpdater,
    SHANGHAI,
    Supplier,
)
from tests.helpers.download.qfq import DAYS, PublishWindows, QFQ_CONFIGURATION, QfqWindowFixture
from tests.helpers.shared.configuration import SQLitePolicyFixture
from trader.download.application.read_published_history import ReadPublishedHistoryUseCase
from trader.download.infra.qfq_sqlite import SQLiteQfqWindowCache
from trader.infra.settings.models import HistoryPreloadSettings
from trader.infra.sqlite_codec import EncodeDate
from trader.infra.sqlite_connection import SQLiteSession, SQLiteTransaction
from trader.recommendation.infra.market_data.published_history_cache import PublishedHistoryCache
from trader.recommendation.infra.market_data.shared_history_projection import SharedHistoryProjection


@pytest.mark.parametrize("profile", ("v2", "v3"))
@pytest.mark.parametrize(
    "field,value",
    (
        ("content_hash", bytes(32)),
        ("start_date", EncodeDate(date(2099, 1, 1))),
        ("end_date", EncodeDate(date(2000, 1, 1))),
    ),
)
def test_modified_database_is_rejected_before_supplier_calls(tmp_path, profile, field, value):
    supplier = Supplier()
    updater = QfqUpdater(tmp_path, supplier)
    observed = datetime.combine(DAYS[-1], datetime.min.time(), tzinfo=SHANGHAI).replace(hour=16)
    assert updater.execute(observed).completed_codes == 1
    cache = updater.v2 if profile == "v2" else updater.v3
    with SQLiteSession(cache.path) as connection, SQLiteTransaction(connection):
        connection.run(f"UPDATE window_binding SET {field}=? WHERE code=? AND profile=?", (value, "600001", profile))
    supplier.calls.clear()
    with pytest.raises(RuntimeError, match="checksum_mismatch"):
        updater.execute(observed)
    assert supplier.calls == []


def test_unchanged_eligibility_does_not_scan_price_rows(tmp_path, monkeypatch):
    cache = SQLiteQfqWindowCache((tmp_path) / "daily_window.sqlite3", "v2", sqlite_policy=SQLitePolicyFixture())
    PublishWindows(cache, (QfqWindowFixture("600001"), QfqWindowFixture("600002")), "fixture")
    read = cache._connection
    statements = []

    def traced(**kwargs):
        connection = read(**kwargs)
        connection.observe_statements(statements.append)
        return connection

    monkeypatch.setattr(cache, "_connection", traced)
    peer = SQLiteQfqWindowCache(cache.path, "v3", sqlite_policy=SQLitePolicyFixture())
    before = DatabaseFingerprints(cache.path.parent)
    assert cache.select_published_codes(peer, frozenset(("600001", "600002"))) == ((), 0)
    assert DatabaseFingerprints(cache.path.parent) == before
    assert not any("daily_price" in sql for sql in statements)
    assert cache.select_published_codes(peer, frozenset(("600001",))) == (("daily_window.sqlite3",), 0)
    assert cache.codes() == frozenset(("600001",))
    assert len(cache.read_code("600001").cells) == 251
    assert len(cache.read_code("600002").cells) == 251
    assert len(peer.read_code("600002").cells) == 61


def test_window_inspection_only_reads_dates_and_reuses_file_verification(tmp_path, monkeypatch):
    cache = SQLiteQfqWindowCache(tmp_path / "daily_window.sqlite3", "v2", sqlite_policy=SQLitePolicyFixture())
    PublishWindows(cache, (QfqWindowFixture(),), "fixture")
    cache.verify_integrity()
    from trader.infra import sqlite_publication

    def unexpected_hash(*_args):
        pytest.fail("unchanged window inspection repeated a file hash")

    monkeypatch.setattr(sqlite_publication, "_digest", unexpected_hash)
    connect = cache._connection
    statements = []

    def traced(**kwargs):
        connection = connect(**kwargs)
        connection.observe_statements(statements.append)
        return connection

    monkeypatch.setattr(cache, "_connection", traced)
    first = cache.inspect_windows(frozenset({"600001"}))
    assert first == cache.inspect_windows(frozenset({"600001"}))
    assert first.states[0].dates == DAYS[-QFQ_CONFIGURATION.v2_sessions:]
    reads = [sql for sql in statements if "FROM daily_price" in sql]
    assert reads and all(sql.startswith("SELECT trade_date FROM daily_price ") for sql in reads)


def test_existing_window_without_receipt_is_rejected_before_republishing(tmp_path):
    updater = QfqUpdater(tmp_path, Supplier())
    PublishWindows(updater.v2, (QfqWindowFixture(),), "fixture")
    receipt = Path(f"{updater.v2.path}.sha256")
    receipt.unlink()
    observed = datetime.combine(DAYS[-1], datetime.min.time(), tzinfo=SHANGHAI).replace(hour=16)

    with pytest.raises(RuntimeError, match="file_missing"):
        updater.execute(observed)

    assert not receipt.exists()


@pytest.mark.parametrize("status", ("unknown", "ever_st"))
def test_market_eligibility_preserves_unknown_and_retains_excluded_window(tmp_path, status):
    class Qualified(Supplier):
        reference = QfqReference(("600001", "600002"))

        def load_qfq_context(self, as_of, sessions):
            return replace(super().load_qfq_context(as_of, sessions), universe=self.reference.eligible_universe)

    supplier = Qualified(codes=("600001", "600002"))
    updater = QfqUpdater(tmp_path, supplier)
    now = datetime.combine(DAYS[-1], datetime.min.time(), tzinfo=SHANGHAI).replace(hour=16)
    assert updater.execute(now).completed_codes == 2
    before = updater.v2.read_code("600002"), updater.v3.read_code("600002")
    source = updater.v2.source_identity("600002")
    supplier.reference = replace(
        supplier.reference,
        st_evidence=tuple(
            replace(item, status=status) if item.code == "600002" else item
            for item in supplier.reference.st_evidence
        ),
    )
    supplier.calls.clear()
    result = updater.execute(now)
    allowed = frozenset({"600001", "600002"} if status == "unknown" else {"600001"})
    assert result.completed_codes == len(allowed) and result.pending_codes == 0
    assert supplier.calls == []
    assert updater.v2.codes() == updater.v3.codes() == allowed
    assert (updater.v2.read_code("600002"), updater.v3.read_code("600002")) == before
    assert updater.v2.completed(DAYS[-1], "600002", source)
    if status == "unknown":
        supplier.reference = QfqReference(("600001", "600002"))
        result = updater.execute(now)
        assert result.completed_codes == result.skipped_codes == 2
        assert supplier.calls == []


def test_explicit_market_sync_rejects_incomplete_database_without_restoring_tables(tmp_path):
    class Qualified(Supplier):
        def load_qfq_context(self, as_of, sessions):
            return replace(super().load_qfq_context(as_of, sessions), universe=QfqReference(("600001",)).eligible_universe)

    supplier = Qualified(codes=("600001",))
    updater = QfqUpdater(tmp_path, supplier)
    now = datetime.combine(DAYS[-1], datetime.min.time(), tzinfo=SHANGHAI).replace(hour=16)
    source = supplier.load_qfq_context(DAYS[-1], 251).source_versions
    identity = f"{source.sdk_version}:{source.content_hash}"
    PublishWindows(updater.v2, (QfqWindowFixture("600001"), QfqWindowFixture("600002")), identity)
    with SQLiteSession(updater.v2.path) as connection, SQLiteTransaction(connection):
        connection.run("DROP TABLE window_population")
    updater.v2.publish_file()
    before = updater.v2.path.read_bytes()
    with pytest.raises(RuntimeError, match="qfq_manifest_unavailable"):
        updater.v2.manifest()
    assert updater.v2.path.read_bytes() == before
    with pytest.raises(sqlite3.DatabaseError, match="schema_unsupported"):
        updater.execute(now)
    assert updater.v2.path.read_bytes() == before
    assert supplier.calls == []


def test_online_projection_matches_full_history_and_keeps_settlement_independent(tmp_path) -> None:
    from tests.helpers.recommendation.market.candidate_history_tail import CALENDAR, NOW, HistoryInput

    class MissingTailHistoryInput(HistoryInput):
        @staticmethod
        def window(code, dates):
            window = HistoryInput.window(code, dates)
            return replace(window, cells=window.cells[:-2]) if code == "600002" else window

    full = MissingTailHistoryInput(251, 0, ("600001", "600002"))
    reader = ReadPublishedHistoryUseCase(full)
    calendar_calls = 0

    def dates():
        nonlocal calendar_calls
        calendar_calls += 1
        return CALENDAR

    projection = PublishedHistoryCache(
        reader,
        lookback_sessions=251,
        outcome_history=reader,
        open_dates=dates,
        monotonic=time.monotonic,
        projection_owner=SharedHistoryProjection(reader, monotonic=time.monotonic, settings=HistoryPreloadSettings(warn_after_seconds=300.0)),
    )
    original = PublishedHistoryCache(reader, lookback_sessions=251, monotonic=time.monotonic, outcome_history=reader, projection_owner=SharedHistoryProjection(reader, monotonic=time.monotonic, settings=HistoryPreloadSettings(warn_after_seconds=300.0)))
    projection.initialize(cancelled=lambda: False)
    original.initialize(cancelled=lambda: False)
    assert calendar_calls == 1  # Startup aligns the shared history projection to the calendar.
    restrictions = {}
    loaded = projection.load(("600001", "600002"), observed_at=NOW, action_restrictions=restrictions)
    assert tuple(loaded) == ("600001",)
    assert calendar_calls == 2  # Freshness is checked once for the whole requested batch.
    assert restrictions == {"600002": {"history_data_pending"}}
    expected = original.load(("600001",), observed_at=NOW)
    assert loaded == expected
    assert projection.summaries(loaded, NOW) == original.summaries(expected, NOW)
    missing = PublishedHistoryCache(
        ReadPublishedHistoryUseCase(SQLiteQfqWindowCache((tmp_path / "missing") / "daily_window.sqlite3", "v2", sqlite_policy=SQLitePolicyFixture())),
        lookback_sessions=251,
        outcome_history=reader,
        monotonic=time.monotonic,
        projection_owner=SharedHistoryProjection(ReadPublishedHistoryUseCase(SQLiteQfqWindowCache((tmp_path / "missing") / "daily_window.sqlite3", "v2", sqlite_policy=SQLitePolicyFixture())), monotonic=time.monotonic, settings=HistoryPreloadSettings(warn_after_seconds=300.0)),
    )
    missing.initialize(cancelled=lambda: False)
    assert missing.read_outcome_bars(("600001",), NOW) == original.read_outcome_bars(("600001",), NOW)
    assert missing.load(("600001",), observed_at=NOW) == {}


@pytest.mark.parametrize("suspension", ("inside", "boundary", "latest", "whole_peer"))
def test_market_publication_accepts_suspension_without_counting_price_rows(tmp_path, suspension):
    suspended_days = {
        "inside": (DAYS[-30],),
        "boundary": (DAYS[-61],),
        "latest": (DAYS[-1],),
        "whole_peer": DAYS[-61:],
    }[suspension]

    class SuspendedSupplier(Supplier):
        def fetch_window(self, security, dates):
            window = super().fetch_window(security, dates)
            return replace(window, cells=tuple(
                replace(cell, status="tencent_inferred_suspended", unadjusted=None, qfq=None)
                if cell.trade_date in suspended_days else cell
                for cell in window.cells
            ))

    supplier = SuspendedSupplier()
    messages = []
    updater = replace(QfqUpdater(tmp_path, supplier), report=lambda message: messages.append(PlainFeedback(message)))
    observed = datetime.combine(DAYS[-1], datetime.min.time(), tzinfo=SHANGHAI).replace(hour=16)

    result = updater.execute(observed)

    assert result.failure_reason is None and not result.needs_retry
    assert result.completed_codes == 1 and result.pending_codes == 0
    assert len(updater.v2.read_code("600001").cells) == 251 - len(suspended_days)
    assert len(updater.v3.read_code("600001").cells) == 61 - len(suspended_days)
    assert any("数据库文件校验" in message and "完成" in message for message in messages)
    if suspension in ("inside", "boundary"):
        before = DatabaseFingerprints(tmp_path)
        resumed = updater.execute(observed)
        assert resumed.failure_reason is None and resumed.skipped_codes == 1
        assert len(supplier.calls) == 1
        assert DatabaseFingerprints(tmp_path) == before


def test_market_publication_uses_persisted_bounds_instead_of_current_configuration(tmp_path):
    updater = QfqUpdater(tmp_path, Supplier())
    published_configuration = replace(QFQ_CONFIGURATION, v3_sessions=50)
    updater.v2.replace_paired_windows(
        updater.v3, (QfqWindowFixture(days=DAYS[1:]),), "fixture", published_configuration,
        calendar=DAYS[1:], completed_day=DAYS[-1],
    )
    before = DatabaseFingerprints(tmp_path)

    updater.v2.verify_integrity()
    assert len(updater.v3.read_code("600001").cells) == 50
    assert DatabaseFingerprints(tmp_path) == before


def test_market_publication_keeps_old_valid_pair_when_another_stock_advances(tmp_path):
    updater = QfqUpdater(tmp_path, IncompleteSupplier(codes=("600001", "600002")))
    PublishWindows(updater.v2, (QfqWindowFixture(days=DAYS[:-1]),), "old-source")
    old_window = updater.v3.read_code("600001")
    observed = datetime.combine(DAYS[-1], datetime.min.time(), tzinfo=SHANGHAI).replace(hour=16)

    result = updater.execute(observed)

    assert result.failure_reason is None
    assert result.completed_codes == 1 and result.pending_codes == 1 and result.needs_retry
    assert updater.v3.read_code("600001") == old_window
    assert updater.v3.read_code("600002").cells[-1].trade_date == DAYS[-1]


@pytest.mark.parametrize(
    "field,value,reason",
    (
        ("source", "other-source", "sqlite_publication_checksum_mismatch"),
        ("end_date", EncodeDate(DAYS[-1] + timedelta(days=1)), "sqlite_publication_checksum_mismatch"),
        ("content_hash", bytes(32), "sqlite_publication_checksum_mismatch"),
    ),
)
def test_market_publication_still_rejects_invalid_identity(tmp_path, field, value, reason):
    updater = QfqUpdater(tmp_path, Supplier())
    observed = datetime.combine(DAYS[-1], datetime.min.time(), tzinfo=SHANGHAI).replace(hour=16)
    assert updater.execute(observed).failure_reason is None
    with SQLiteSession(updater.v2.path) as connection, SQLiteTransaction(connection, immediate=True):
        connection.run(f"UPDATE window_binding SET {field}=? WHERE profile='v3'", (value,))

    with pytest.raises(RuntimeError, match=reason):
        updater.execute(observed)


def test_market_publication_check_rejects_corrupted_pair(tmp_path):
    updater = QfqUpdater(tmp_path, Supplier(codes=("600001",)))
    observed = datetime.combine(DAYS[-1], datetime.min.time(), tzinfo=SHANGHAI).replace(hour=16)
    result = updater.execute(observed)
    assert result.failure_reason is None
    with SQLiteSession(tmp_path / "daily_window.sqlite3") as connection, SQLiteTransaction(connection, immediate=True):
        connection.run("DELETE FROM window_binding WHERE profile='v3'")
    with pytest.raises(RuntimeError, match="checksum_mismatch"):
        updater.execute(observed)
    with pytest.raises(RuntimeError, match="checksum_mismatch"):
        updater.v2.verify_integrity()
