"""Nondefault policy_config configuration affects real SQLite without weakening publication atomicity."""

import json
import shutil
import sqlite3
from dataclasses import replace
from pathlib import Path
from unittest.mock import Mock, call

import pytest

from tests.helpers.training.training_resources import TrainingSampleSettingsFixture
from trader.bootstrap import BuildSQLitePolicy
from trader.infra.disk_types import DiskProfile
from trader.infra.settings import LoadRuntimeSettings
from trader.infra.settings.models import SQLiteSettings
from trader.infra.sqlite_connection import (
    OpenSQLiteConnection,
    SQLiteConnectionOptions,
    SQLiteSession,
    SQLiteTransaction,
)
from trader.infra.sqlite_observation import SQLiteObservation
from trader.infra.sqlite_policy import SQLiteIoPolicy


@pytest.mark.parametrize("medium,timeout_ms", (("hdd", 41), ("ssd", 73)))
def test_sqlite_json_reaches_download_training_and_recommendation_adapters(tmp_path, monkeypatch, medium, timeout_ms):
    from trader.download.infra.reference_index import SQLiteReferenceIndex
    from trader.infra import sqlite_connection
    from trader.recommendation.infra.persistence.publication_sequence import PublicationSequence
    from trader.training.infra.sample_index import SQLiteTrainingSampleIndex

    root = Path(__file__).resolve().parents[4]
    shutil.copytree(root / "config", tmp_path / "config")
    runtime_path = tmp_path / "config/runtime.json"
    runtime = json.loads(runtime_path.read_text())
    runtime["disk_medium"] = medium
    runtime_path.write_text(json.dumps(runtime))
    policy_path = tmp_path / "config/sqlite.json"
    policy_config = json.loads(policy_path.read_text())
    policy_config["sqlite_policy"][medium] = {
        "connection_timeout_seconds": timeout_ms / 1000,
        "read_window_rows": 3,
        "transaction_batch_rows": 2,
        "checkpoint_mode": "PASSIVE",
    }
    policy_path.write_text(json.dumps(policy_config))
    policy = BuildSQLitePolicy(LoadRuntimeSettings(runtime_path))
    seen = []
    configure = sqlite_connection._configure_database

    def observe(driver, options):
        configure(driver, options)
        seen.append(driver.execute("PRAGMA busy_timeout").fetchone()[0])

    monkeypatch.setattr(sqlite_connection, "_configure_database", observe)
    SQLiteReferenceIndex(tmp_path / "reference.sqlite3", sqlite_policy=policy).merge_st(())
    with SQLiteTrainingSampleIndex(tmp_path / "samples.sqlite3", ("fixture_feature",), sqlite_policy=policy, sample_settings=TrainingSampleSettingsFixture()):
        pass
    PublicationSequence(tmp_path / "sequence.sqlite3", sqlite_policy=policy).initialize()
    assert seen == [timeout_ms, timeout_ms, timeout_ms]


def test_composition_selects_explicit_detected_and_unknown_medium(monkeypatch):
    settings = LoadRuntimeSettings(Path(__file__).resolve().parents[4] / "config/runtime.json")
    hdd = SQLiteIoPolicy(0.03, 3, 2, "PASSIVE")
    ssd = SQLiteIoPolicy(0.07, 7, 5, "RESTART")
    settings = replace(settings, sqlite_policy=SQLiteSettings(hdd, ssd))
    assert BuildSQLitePolicy(replace(settings, disk_medium="hdd")) is hdd
    assert BuildSQLitePolicy(replace(settings, disk_medium="ssd")) is ssd
    for medium, expected in (("ssd", ssd), ("hdd", hdd), ("unknown", hdd)):
        monkeypatch.setattr("trader.bootstrap.DiskProbe.inspect", lambda _self, _path, kind=medium: DiskProfile(kind, "test", "automatic", "test"))
        assert BuildSQLitePolicy(replace(settings, disk_medium=None)) is expected


def test_policy_bounds_driver_batches_but_keeps_one_atomic_transaction():
    connection = OpenSQLiteConnection(":memory:", sqlite_policy=SQLiteIoPolicy(0.05, 3, 2, "TRUNCATE"))
    statements = []
    changes_before_consumption = []

    def rows():
        for value in range(7):
            changes_before_consumption.append(connection.total_changes)
            yield (value,)

    connection.observe_statements(statements.append)
    try:
        connection.run("CREATE TABLE facts(value INTEGER PRIMARY KEY)")
        with SQLiteTransaction(connection):
            result = connection.run_many("INSERT INTO facts VALUES (?)", rows())
            assert result.rowcount == 7
            result.close()
        assert changes_before_consumption == [0, 0, 2, 2, 4, 4, 6]
        assert statements.count("BEGIN") == statements.count("COMMIT") == 1
        result = connection.run("SELECT value FROM facts ORDER BY value")
        cursor = Mock(wraps=result._cursor)
        result._cursor = cursor
        assert [row["value"] for row in result.fetchmany(5)] == [0, 1, 2, 3, 4]
        assert [row["value"] for row in result.fetchall()] == [5, 6]
        assert cursor.fetchmany.call_args_list == [call(3), call(2), call(3), call(3)]
        with pytest.raises(sqlite3.IntegrityError), SQLiteTransaction(connection):
            connection.run_many("INSERT INTO facts VALUES (?)", ((7,), (8,), (0,)))
        assert connection.run("SELECT COUNT(*) FROM facts").require_one()[0] == 7
        assert statements.count("COMMIT") == 1
        assert connection.run_many("INSERT INTO facts VALUES (?)", ()).rowcount == 0
        with pytest.raises(sqlite3.ProgrammingError):
            connection.run_many("SELECT 1", ())
    finally:
        connection.close()


@pytest.mark.parametrize("mode", ("PASSIVE", "RESTART", "TRUNCATE"))
def test_configured_timeout_and_checkpoint_reach_sqlite(tmp_path, mode):
    policy = SQLiteIoPolicy(0.023, 3, 2, mode)
    with SQLiteSession(tmp_path / "facts.sqlite3", SQLiteConnectionOptions(journal_mode="WAL"), sqlite_policy=policy) as connection:
        assert connection.run("PRAGMA busy_timeout").require_one()[0] == 23
        statements = []
        connection.observe_statements(statements.append)
        connection.run("CREATE TABLE facts(value INTEGER)")
        with SQLiteTransaction(connection):
            connection.run("INSERT INTO facts VALUES (1)")
        connection.checkpoint()
        assert f"PRAGMA wal_checkpoint({mode})" in statements


def test_passive_checkpoint_rejects_incomplete_wal_before_file_publication(tmp_path):
    policy = SQLiteIoPolicy(0.01, 3, 2, "PASSIVE")
    path = tmp_path / "facts.sqlite3"
    with SQLiteSession(path, SQLiteConnectionOptions(journal_mode="WAL"), sqlite_policy=policy) as writer:
        writer.run("CREATE TABLE facts(value INTEGER)")
        writer.run("INSERT INTO facts VALUES (1)")
        with SQLiteSession(path, SQLiteConnectionOptions(read_only=True), sqlite_policy=policy) as reader:
            with SQLiteTransaction(reader):
                assert reader.run("SELECT value FROM facts").require_one()[0] == 1
                writer.run("INSERT INTO facts VALUES (2)")
                with pytest.raises(sqlite3.OperationalError, match="checkpoint_incomplete"):
                    writer.checkpoint()
        writer.checkpoint()


def test_batched_failure_counts_only_rows_attempted_by_sqlite():
    observation = SQLiteObservation()
    with SQLiteSession(":memory:", sqlite_policy=SQLiteIoPolicy(0.01, 3, 2, "PASSIVE")) as connection:
        connection.run("CREATE TABLE facts(value INTEGER PRIMARY KEY)")
        with pytest.raises(sqlite3.IntegrityError), SQLiteTransaction(connection):
            with observation.bind():
                connection.run_many("INSERT INTO facts VALUES (?)", ((1,), (2,), (1,), (3,)))
        assert observation.snapshot().statements == 3
        assert connection.run("SELECT COUNT(*) FROM facts").require_one()[0] == 0


def test_batching_snapshots_reused_mutable_parameter_rows():
    def parameters():
        row = [0]
        for value in range(5):
            row[0] = value
            yield row

    with SQLiteSession(":memory:", sqlite_policy=SQLiteIoPolicy(0.01, 3, 2, "PASSIVE")) as connection:
        connection.run("CREATE TABLE facts(value INTEGER PRIMARY KEY)")
        with SQLiteTransaction(connection):
            connection.run_many("INSERT INTO facts VALUES (?)", parameters())
        assert [row[0] for row in connection.run("SELECT value FROM facts ORDER BY value")] == list(range(5))
