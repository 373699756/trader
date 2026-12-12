"""Publication checks operate on files, including WAL, without scanning table rows."""

from pathlib import Path
import sqlite3
import json

import pytest

from tests.helpers.shared.configuration import SQLitePolicyFixture
from trader.infra import sqlite_publication as module
from trader.infra.sqlite_connection import SQLiteConnection, SQLiteConnectionOptions, SQLiteSession, SQLiteTransaction


def _create(path: Path) -> None:
    with SQLiteSession(path, sqlite_policy=SQLitePolicyFixture()) as connection, SQLiteTransaction(connection):
        connection.run("CREATE TABLE prices(code TEXT PRIMARY KEY,price REAL)")
        connection.run("INSERT INTO prices VALUES('600001',10)")
        connection.run("PRAGMA user_version=2")


def test_publication_and_load_never_scan_business_rows(tmp_path, monkeypatch):
    path = tmp_path / "prices.sqlite3"
    _create(path)
    statements = []
    run = SQLiteConnection.run

    def tracked(connection, sql, parameters=()):
        statements.append(sql)
        assert "prices" not in sql.lower()
        assert "integrity_check" not in sql.lower() and "quick_check" not in sql.lower()
        return run(connection, sql, parameters)

    monkeypatch.setattr(SQLiteConnection, "run", tracked)
    published = module.PublishSQLiteFile(path, sqlite_policy=SQLitePolicyFixture())
    loaded = module.VerifySQLiteFile(path, sqlite_policy=SQLitePolicyFixture())
    assert loaded.fingerprint == published
    assert statements and all("sqlite_master" in statement for statement in statements)


def test_file_tampering_invalidates_previous_verification(tmp_path):
    path = tmp_path / "prices.sqlite3"
    _create(path)
    module.PublishSQLiteFile(path, sqlite_policy=SQLitePolicyFixture())
    previous = module.VerifySQLiteFile(path, sqlite_policy=SQLitePolicyFixture())
    with SQLiteSession(path) as connection, SQLiteTransaction(connection):
        connection.run("UPDATE prices SET price=11")
    with pytest.raises(module.SqlitePublicationError, match="checksum_mismatch"):
        module.VerifySQLiteFile(path, sqlite_policy=SQLitePolicyFixture(), previous=previous)
    module.PublishSQLiteFile(path, sqlite_policy=SQLitePolicyFixture())
    assert module.VerifySQLiteFile(path, sqlite_policy=SQLitePolicyFixture()).fingerprint != previous.fingerprint


def test_receipts_require_current_fields_and_correct_content_digest(tmp_path):
    path = tmp_path / "prices.sqlite3"
    _create(path)
    fingerprint = module.PublishSQLiteFile(path, sqlite_policy=SQLitePolicyFixture())
    receipt = Path(f"{path}.sha256")
    payload = json.loads(receipt.read_text())
    assert "schema_version" not in payload
    payload["schema_version"] = 999
    receipt.write_text(json.dumps(payload))
    with pytest.raises(module.SqlitePublicationError, match="receipt_invalid"):
        module.VerifySQLiteFile(path, sqlite_policy=SQLitePolicyFixture())
    payload.pop("schema_version")
    receipt.write_text(json.dumps(payload))
    assert module.VerifySQLiteFile(path, sqlite_policy=SQLitePolicyFixture()).fingerprint == fingerprint
    payload["database_sha256"] = "0" * 64
    receipt.write_text(json.dumps(payload))
    with pytest.raises(module.SqlitePublicationError, match="checksum_mismatch"):
        module.VerifySQLiteFile(path, sqlite_policy=SQLitePolicyFixture())


def test_unchanged_load_uses_caller_owned_verification(tmp_path, monkeypatch):
    path = tmp_path / "prices.sqlite3"
    _create(path)
    module.PublishSQLiteFile(path, sqlite_policy=SQLitePolicyFixture())
    previous = module.VerifySQLiteFile(path, sqlite_policy=SQLitePolicyFixture())

    def forbidden(*args):
        raise AssertionError("unchanged file must not be hashed again")

    monkeypatch.setattr(module, "_digest", forbidden)
    assert module.VerifySQLiteFile(path, sqlite_policy=SQLitePolicyFixture(), previous=previous) is previous


def test_wal_changes_are_checked_even_when_main_file_is_unchanged(tmp_path):
    path = tmp_path / "prices.sqlite3"
    with SQLiteSession(path, SQLiteConnectionOptions(journal_mode="WAL")) as writer:
        with SQLiteTransaction(writer):
            writer.run("CREATE TABLE prices(price REAL)")
            writer.run("INSERT INTO prices VALUES(10)")
            writer.run("PRAGMA user_version=2")
        main_bytes = path.read_bytes()
        module.PublishSQLiteFile(path, sqlite_policy=SQLitePolicyFixture())
        previous = module.VerifySQLiteFile(path, sqlite_policy=SQLitePolicyFixture())
        assert previous.fingerprint.wal_size > 0
        with SQLiteTransaction(writer):
            writer.run("UPDATE prices SET price=11")
        assert path.read_bytes() == main_bytes
        with pytest.raises(module.SqlitePublicationError, match="checksum_mismatch"):
            module.VerifySQLiteFile(path, sqlite_policy=SQLitePolicyFixture(), previous=previous)


def test_rewritten_receipt_is_checked_without_rehashing_unchanged_database(tmp_path, monkeypatch):
    path = tmp_path / "prices.sqlite3"
    _create(path)
    module.PublishSQLiteFile(path, sqlite_policy=SQLitePolicyFixture())
    previous = module.VerifySQLiteFile(path, sqlite_policy=SQLitePolicyFixture())
    receipt = Path(str(path) + ".sha256")
    receipt.write_bytes(receipt.read_bytes())

    def forbidden(*_args):
        pytest.fail("a receipt-only change must not reread the database body")

    monkeypatch.setattr(module, "_digest", forbidden)
    assert module.VerifySQLiteFile(path, sqlite_policy=SQLitePolicyFixture(), previous=previous).fingerprint == previous.fingerprint
    payload = json.loads(receipt.read_text())
    payload["database_sha256"] = "0" * 64
    receipt.write_text(json.dumps(payload))
    with pytest.raises(module.SqlitePublicationError, match="checksum_mismatch"):
        module.VerifySQLiteFile(path, sqlite_policy=SQLitePolicyFixture(), previous=previous)


def test_wal_only_change_hashes_only_the_changed_wal(tmp_path, monkeypatch):
    path = tmp_path / "prices.sqlite3"
    with SQLiteSession(path, SQLiteConnectionOptions(journal_mode="WAL")) as writer:
        with SQLiteTransaction(writer):
            writer.run("CREATE TABLE prices(price REAL)")
            writer.run("INSERT INTO prices VALUES(10)")
        module.PublishSQLiteFile(path, sqlite_policy=SQLitePolicyFixture())
        previous = module.VerifySQLiteFile(path, sqlite_policy=SQLitePolicyFixture(), file_only=True)
        with SQLiteTransaction(writer):
            writer.run("UPDATE prices SET price=11")
        module.PublishSQLiteFile(path, sqlite_policy=SQLitePolicyFixture())
        original = module._digest
        calls = []

        def tracked(source, size, check):
            calls.append(source)
            return original(source, size, check)

        monkeypatch.setattr(module, "_digest", tracked)
        module.VerifySQLiteFile(path, sqlite_policy=SQLitePolicyFixture(), previous=previous, file_only=True)
        assert calls == [Path(str(path) + "-wal")]


def test_incomplete_or_cancelled_publication_never_creates_a_receipt(tmp_path):
    path = tmp_path / "prices.sqlite3"
    _create(path)
    with pytest.raises(module.SqlitePublicationError, match="file_missing"):
        module.VerifySQLiteFile(path, sqlite_policy=SQLitePolicyFixture())

    def cancelled():
        raise InterruptedError("cancelled")

    with pytest.raises(InterruptedError):
        module.PublishSQLiteFile(path, sqlite_policy=SQLitePolicyFixture(), check=cancelled)
    assert not Path(f"{path}.sha256").exists()


def test_non_sqlite_replacement_reports_publication_error_with_cause(tmp_path):
    path = tmp_path / "prices.sqlite3"
    _create(path)
    module.PublishSQLiteFile(path, sqlite_policy=SQLitePolicyFixture())
    previous = module.VerifySQLiteFile(path, sqlite_policy=SQLitePolicyFixture())
    replacement = path.with_suffix(".replacement")
    replacement.write_bytes(b"x" * path.stat().st_size)
    replacement.replace(path)

    with pytest.raises(module.SqlitePublicationError, match="database_unreadable") as raised:
        module.VerifySQLiteFile(path, sqlite_policy=SQLitePolicyFixture(), previous=previous)

    assert isinstance(raised.value.__cause__, sqlite3.DatabaseError)


def test_file_only_verification_reuses_receipt_owner_without_opening_sqlite(tmp_path, monkeypatch):
    path = tmp_path / "prices.sqlite3"
    _create(path)
    published = module.PublishSQLiteFile(path, sqlite_policy=SQLitePolicyFixture())
    before = path.read_bytes()

    def forbidden(*_arguments, **_keywords):
        pytest.fail("file-only verification must not open SQLite or create WAL/SHM")

    monkeypatch.setattr(module, "OpenSQLiteConnection", forbidden)
    verified = module.VerifySQLiteFile(path, sqlite_policy=SQLitePolicyFixture(), file_only=True)
    assert verified.fingerprint == published and verified.sqlite_readability_verified is False
    assert path.read_bytes() == before
    receipt = Path(str(path) + ".sha256")
    payload = json.loads(receipt.read_text())
    payload["database_sha256"] = "0" * 64
    receipt.write_text(json.dumps(payload))
    with pytest.raises(module.SqlitePublicationError, match="checksum_mismatch"):
        module.VerifySQLiteFile(path, sqlite_policy=SQLitePolicyFixture(), file_only=True)


def test_file_only_memo_cannot_skip_default_sqlite_readability_check(tmp_path, monkeypatch):
    path = tmp_path / "prices.sqlite3"
    _create(path)
    module.PublishSQLiteFile(path, sqlite_policy=SQLitePolicyFixture())
    previous = module.VerifySQLiteFile(path, sqlite_policy=SQLitePolicyFixture(), file_only=True)
    original = module.OpenSQLiteConnection
    calls = 0

    def tracked(*arguments, **keywords):
        nonlocal calls
        calls += 1
        return original(*arguments, **keywords)

    monkeypatch.setattr(module, "OpenSQLiteConnection", tracked)
    verified = module.VerifySQLiteFile(path, sqlite_policy=SQLitePolicyFixture(), previous=previous)
    assert calls == 1 and verified.sqlite_readability_verified is True
    assert verified.fingerprint == previous.fingerprint
