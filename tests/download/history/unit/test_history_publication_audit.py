from __future__ import annotations

from tests.helpers.shared.tool_cli import BuildToolCommands, ParseBusinessOptions, ParseToolArguments

from scripts.core.catalog import SelectionArguments

import hashlib
import json
from datetime import date

import pytest

from scripts.core.contracts import DiagnosticResult
from scripts.core.projections import BuildReport
from scripts.download.history.history_publication_audit import AuditHistoryPublication
from tests.helpers.download.configuration import HistorySyncConfigurationFixture
from tests.helpers.shared.configuration import SQLitePolicyFixture
from tests.helpers.download.history_fixtures import RunHistoryFixture
from tests.helpers.download.history.infra.history_sync import FakeSupplier, NOW
from trader.download.infra.history_control_index import HistoryControlIndex
from trader.download.infra.history_prices import HistoryPricePartitionError
from trader.infra.sqlite_codec import EncodeDate
from trader.infra.sqlite_connection import SQLiteSession, SQLiteTransaction


def _seed(root, days=(date(2026, 9, 8), date(2026, 9, 9), date(2026, 9, 10))):
    configuration = HistorySyncConfigurationFixture(
        root, sessions=3, reread_sessions=2, minimum_free_bytes=0, reference_root=root.parent / "reference"
    )
    assert RunHistoryFixture(configuration, FakeSupplier(days), clock=lambda: NOW).state == "completed"


def test_complete_history_is_verified_without_mutation_and_projected(tmp_path):
    root = tmp_path / "history"
    _seed(root)
    paths = tuple(root.glob("*.sqlite3"))
    before = tuple((p.stat().st_mtime_ns, hashlib.sha256(p.read_bytes()).digest()) for p in paths)
    report = AuditHistoryPublication(root, sqlite_policy=SQLitePolicyFixture())
    assert report["status"] == "passed"
    assert report["summary"]["verified_rows"] == 6
    assert report["summary"]["stocks"] == 2
    assert report["summary"]["receipts"]["gap_days"] == 0
    assert before == tuple((p.stat().st_mtime_ns, hashlib.sha256(p.read_bytes()).digest()) for p in paths)
    assert "600001" not in json.dumps(report)
    options = ParseBusinessOptions(ParseToolArguments([
        *SelectionArguments('history-publication'), "--history-root", str(root),
    ]))
    command, = BuildToolCommands(options)
    assert "scripts.download.history.history_publication_audit" in command.argv
    assert str(root) in command.argv
    projected = BuildReport("history-publication", [DiagnosticResult(command.name, 0, 1, report, None)])
    assert projected["checks"][0]["summary"]["verified_rows"] == 6
    assert projected["checks"][0]["summary"]["receipts"]["outside_universe_tasks"] == 0


@pytest.mark.parametrize(("sql", "reason"), [
    ("UPDATE download_batch SET sync_sequence=sync_sequence+1", "history_batch_publication_mismatch"),
    ("UPDATE download_batch SET cutoff_date=cutoff_date-1", "history_batch_publication_mismatch"),
    ("UPDATE download_tasks SET tencent_done=0", "history_tasks_unfinished"),
    ("DELETE FROM download_tasks", "history_task_membership_mismatch"),
])
def test_published_content_does_not_hide_unfinished_work(tmp_path, sql, reason):
    _seed(tmp_path)
    with SQLiteSession(tmp_path / "catalog.sqlite3") as connection, SQLiteTransaction(connection):
        connection.run(sql)
    report = AuditHistoryPublication(tmp_path, sqlite_policy=SQLitePolicyFixture())
    assert report["status"] == "degraded"
    assert reason in report["summary"]["pending"]


def test_retained_checkpoints_cannot_change_the_published_task_population(tmp_path):
    _seed(tmp_path, days=(date(2026, 9, 7), date(2026, 9, 9), date(2026, 9, 10)))
    catalog = tmp_path / "catalog.sqlite3"
    policy = SQLitePolicyFixture()
    day = EncodeDate(date(2026, 9, 10))
    expired = EncodeDate(date(2026, 9, 6))
    closed = EncodeDate(date(2026, 9, 8))
    with SQLiteSession(catalog) as connection, SQLiteTransaction(connection):
        connection.run_many("INSERT INTO download_tasks(code,tencent_done) VALUES(?,?)", (
            ("600003", 1), ("600004", 0), ("600005", 1),
        ))
        for code, stamp in (("600004", day), ("600001", expired), ("600001", closed)):
            connection.run("INSERT INTO download_gaps VALUES(?,?)", (code, stamp))
            connection.run(
                "INSERT INTO price_repair_attempt VALUES(?,?,'fixture','failed','timeout',NULL)", (code, stamp),
            )
        connection.run("INSERT INTO price_replacement VALUES('600004',?,1,'main','tencent','retained')", (day,))
    before = catalog.read_bytes()
    report = AuditHistoryPublication(tmp_path, sqlite_policy=policy)
    assert report["status"] == "passed" and not report["summary"]["pending"]
    receipts = report["summary"]["receipts"]
    assert receipts["tasks"] == 2 and receipts["outside_universe_tasks"] == 3
    assert receipts["unfinished_tasks"] == receipts["gap_days"] == receipts["gap_stocks"] == 0
    assert receipts["unresolved_repair_days"] == receipts["replacement_rows"] == 0
    assert receipts["repair_attempts"] == []
    assert catalog.read_bytes() == before

    with SQLiteSession(catalog) as connection, SQLiteTransaction(connection):
        connection.run("DELETE FROM download_tasks WHERE code='600001'")
        connection.run("UPDATE download_tasks SET tencent_done=0 WHERE code='600002'")
        connection.run("UPDATE price_replacement SET code='600002',trade_date=?,sync_sequence=2", (expired,))
    changed = AuditHistoryPublication(tmp_path, sqlite_policy=policy)
    assert changed["status"] == "degraded"
    assert set(changed["summary"]["pending"]) == {
        "history_task_membership_mismatch", "history_tasks_unfinished", "history_replacement_pending",
    }


def test_price_gap_and_failed_repair_remain_pending(tmp_path):
    _seed(tmp_path)
    day = EncodeDate(date(2026, 9, 10))
    with SQLiteSession(tmp_path / "catalog.sqlite3") as connection, SQLiteTransaction(connection):
        connection.run("INSERT INTO download_gaps VALUES(?,?)", ("600001", day))
        connection.run(
            "INSERT INTO price_repair_attempt VALUES(?,?,'fixture','failed','timeout',NULL)", ("600001", day)
        )
    report = AuditHistoryPublication(tmp_path, sqlite_policy=SQLitePolicyFixture())
    assert report["status"] == "degraded"
    assert report["summary"]["receipts"]["unresolved_repair_days"] == 1
    assert report["summary"]["receipts"]["repair_attempts"] == [{"state": "failed", "days": 1, "stocks": 1}]
    assert "history_price_gaps" in report["summary"]["pending"]


def test_media_content_corruption_is_rejected(tmp_path):
    _seed(tmp_path)
    with SQLiteSession(tmp_path / "prices_2026.sqlite3") as connection, SQLiteTransaction(connection):
        connection.run("UPDATE daily_price_revision SET content_hash=?", (b"x" * 32,))
    with pytest.raises(HistoryPricePartitionError):
        AuditHistoryPublication(tmp_path, sqlite_policy=SQLitePolicyFixture())


def test_changed_publication_cannot_pass(tmp_path, monkeypatch):
    _seed(tmp_path)
    original = HistoryControlIndex.load_published_state
    calls = 0

    def load(self):
        nonlocal calls
        calls += 1
        return original(self) if calls == 1 else None

    monkeypatch.setattr(HistoryControlIndex, "load_published_state", load)
    report = AuditHistoryPublication(tmp_path, sqlite_policy=SQLitePolicyFixture())
    assert report["status"] == "failed"
    assert report["summary"]["failures"] == ["history_changed_during_audit"]


def test_missing_database_is_not_initialized(tmp_path):
    with pytest.raises(FileNotFoundError):
        AuditHistoryPublication(tmp_path, sqlite_policy=SQLitePolicyFixture())
    assert not tuple(tmp_path.iterdir())
