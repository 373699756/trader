
from tests.helpers.shared.configuration import SQLitePolicyFixture
from concurrent.futures import ThreadPoolExecutor

import pytest

from trader.infra.sqlite_connection import SQLiteSession, SQLiteTransaction
from trader.recommendation.infra.persistence.publication_sequence import PublicationSequence


def test_construction_is_inert_and_restart_skips_reserved_numbers(tmp_path):
    path = tmp_path / "sequence.sqlite3"
    first = PublicationSequence(path, block_size=8, sqlite_policy=SQLitePolicyFixture())
    assert not path.exists()
    with pytest.raises(RuntimeError, match="not_initialized"):
        first.allocate()
    first.initialize()
    local = first.allocate(width=2)
    assert first.allocate() == local + 2
    restarted = PublicationSequence(path, block_size=8, sqlite_policy=SQLitePolicyFixture())
    restarted.initialize()
    assert restarted.allocate() > local + 7
    assert first.allocate() < restarted.allocate()
    with SQLiteSession(path) as connection:
        tables = {row[0] for row in connection.run("SELECT name FROM sqlite_master WHERE type='table'")}
        assert tables == {"publication_sequence"}
        assert connection.run("PRAGMA user_version").require_one()[0] == 0


def test_recovered_legacy_coordinate_advances_the_persistent_reservation(tmp_path):
    path = tmp_path / "sequence.sqlite3"
    first = PublicationSequence(path, block_size=8, sqlite_policy=SQLitePolicyFixture())
    first.initialize()
    legacy = 10_000
    first.prepare(width=2, minimum=legacy + 1)
    new = first.allocate(width=2, minimum=legacy + 1)
    assert new > legacy
    restarted = PublicationSequence(path, block_size=8, sqlite_policy=SQLitePolicyFixture())
    restarted.initialize()
    assert restarted.allocate() > new + 1


def test_concurrent_instances_and_exhausted_blocks_never_reuse_coordinates(tmp_path):
    path = tmp_path / "sequence.sqlite3"
    instances = [PublicationSequence(path, block_size=8, sqlite_policy=SQLitePolicyFixture()) for _ in range(4)]
    with ThreadPoolExecutor(max_workers=4) as pool:
        list(pool.map(lambda sequence: sequence.initialize(), instances))
        def allocate_pair(sequence):
            sequence.prepare(width=2)
            return sequence.allocate(width=2)

        values = []
        for _ in range(50):
            values.extend(pool.map(allocate_pair, instances))
    reserved = {number for start in values for number in (start, start + 1)}
    assert len(reserved) == 400
    restarted = PublicationSequence(path, block_size=8, sqlite_policy=SQLitePolicyFixture())
    restarted.initialize()
    assert restarted.allocate() > max(reserved)


def test_exhaustion_does_not_open_sqlite_or_consume_coordinates(tmp_path, monkeypatch):
    sequence = PublicationSequence(tmp_path / "sequence.sqlite3", block_size=2, sqlite_policy=SQLitePolicyFixture())
    sequence.initialize()
    assert sequence.allocate(width=2) == 1

    def unexpected_database(*args, **kwargs):
        pytest.fail("hot publication path opened SQLite")

    with monkeypatch.context() as patch:
        patch.setattr("trader.recommendation.infra.persistence.publication_sequence.SQLiteSession", unexpected_database)
        with pytest.raises(RuntimeError, match="reservation_exhausted"):
            sequence.allocate()
    sequence.prepare(width=2)
    assert sequence.allocate(width=2) == 3


@pytest.mark.parametrize("reserved_until", [-1, "corrupt", 2**63 - 1])
def test_invalid_persistent_coordinate_fails_closed(tmp_path, reserved_until):
    path = tmp_path / "sequence.sqlite3"
    first = PublicationSequence(path, block_size=8, sqlite_policy=SQLitePolicyFixture())
    first.initialize()
    with SQLiteSession(path) as connection, SQLiteTransaction(connection):
        connection.run("PRAGMA ignore_check_constraints=ON")
        connection.run("UPDATE publication_sequence SET reserved_until=?", (reserved_until,))
    with pytest.raises(RuntimeError, match="invalid"):
        PublicationSequence(path, block_size=8, sqlite_policy=SQLitePolicyFixture()).initialize()


def test_deleted_reservation_cannot_reset_a_previous_sequence(tmp_path):
    path = tmp_path / "sequence.sqlite3"
    first = PublicationSequence(path, block_size=8, sqlite_policy=SQLitePolicyFixture())
    first.initialize()
    first.allocate()
    with SQLiteSession(path) as connection, SQLiteTransaction(connection):
        connection.run("DELETE FROM publication_sequence")
    with pytest.raises(RuntimeError, match="invalid"):
        PublicationSequence(path, block_size=8, sqlite_policy=SQLitePolicyFixture()).initialize()
