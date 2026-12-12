"""Only a validated reference from the same Shanghai date supplies a cached calendar."""

from tests.helpers.shared.configuration import SQLitePolicyFixture

import sqlite3
from dataclasses import replace
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import pytest

from tests.helpers.shared.reference_fixtures import PreparedFixture
from trader.download.application.prepare_reference import ReferenceDatabaseIncompatibleError
from trader.download.domain.history_reference import HistoryStEvidence
from trader.download.infra.akshare_calendar import AkshareCalendarTimeoutError
from trader.download.infra.reference_index import SQLiteReferenceIndex
from trader.infra.sqlite_connection import SQLiteConnection, SQLiteConnectionOptions, SQLiteSession, SQLiteTransaction

_NOW = datetime(2026, 10, 26, 20, tzinfo=ZoneInfo("Asia/Shanghai"))


def test_historical_reference_requires_same_session_completed_capture(tmp_path):
    publication = SQLiteReferenceIndex(tmp_path / "company_st.sqlite3", sqlite_policy=SQLitePolicyFixture())
    checked_at = _NOW.replace(hour=13)
    completed_at = checked_at + timedelta(minutes=30)
    reference = PreparedFixture(checked_at)
    publication.publish(reference, reference.st_evidence, completion_clock=lambda: completed_at)
    assert publication.read_as_of(checked_at + timedelta(minutes=15)) is None
    captured = publication.read_as_of(checked_at.replace(hour=15))
    assert captured is not None and captured.reference == reference
    assert captured.completed_at == completed_at
    assert publication.read_as_of(checked_at + timedelta(days=1)) is None
    assert publication.read_as_of(checked_at - timedelta(days=1)) is None
    following = PreparedFixture(checked_at + timedelta(days=1))
    publication.publish(following, following.st_evidence)
    assert publication.read_as_of(checked_at + timedelta(days=1, hours=2)) is None


@pytest.mark.parametrize("other_writer", (False, True), ids=("reader", "writer"))
@pytest.mark.parametrize("hour", (15, 0), ids=("close", "midnight"))
def test_reference_observation_waits_for_other_readers_and_writers(tmp_path, other_writer, hour):
    cutoff = _NOW.replace(hour=hour)
    checked = cutoff - timedelta(seconds=2)
    path = tmp_path / "reference.sqlite3"
    policy = replace(SQLitePolicyFixture(), connection_timeout_seconds=0.05)
    index = SQLiteReferenceIndex(path, sqlite_policy=policy)
    original = PreparedFixture(checked, open_dates=(checked.date(),))
    index.publish(original, original.st_evidence, completion_clock=lambda: checked)
    updated = replace(original, industry_version="new")
    observed = []
    now = cutoff - timedelta(seconds=1)

    def clock():
        observed.append(now)
        return now

    with SQLiteSession(path) as holder, SQLiteTransaction(holder, immediate=other_writer):
        holder.run("SELECT publication_id FROM reference_current").require_one()
        with pytest.raises(ValueError, match="reference_database_unavailable"):
            index.publish(updated, updated.st_evidence, completion_clock=clock)
        assert observed == []
        assert index.read() == original

    now = cutoff + timedelta(seconds=1)
    assert index.publish(updated, updated.st_evidence, completion_clock=clock) == updated
    assert index.read() == updated and observed == [now]
    if hour == 0:
        assert index.read_as_of(now) is None
        assert index.read_as_of(cutoff - timedelta(microseconds=1)).reference == original
    else:
        assert index.read_as_of(cutoff).reference == original
        current = index.read_as_of(now)
        assert current.reference == updated and current.completed_at == now


def test_clock_rollback_cannot_replace_newer_reference_without_same_day_observation(tmp_path):
    index = SQLiteReferenceIndex(tmp_path / "reference.sqlite3", sqlite_policy=SQLitePolicyFixture())
    older = PreparedFixture(_NOW, open_dates=(_NOW.date(),))
    newer_day = _NOW + timedelta(days=1)
    newer = PreparedFixture(newer_day, open_dates=(newer_day.date(),))
    index.publish(newer, newer.st_evidence, completion_clock=lambda: newer_day + timedelta(days=1))
    assert index.read_as_of(newer_day) is None
    with pytest.raises(ValueError, match="reference_observation_time_conflict"):
        index.publish(older, older.st_evidence, completion_clock=lambda: _NOW)
    assert index.read() == newer
    assert index.read_as_of(_NOW) is None
    with pytest.raises(ValueError, match="reference_publication_missing"):
        index.read(older.identity)


def test_same_day_calendar_reuse_preserves_reference_and_avoids_supplier(tmp_path):
    publication = SQLiteReferenceIndex(tmp_path / "company_st.sqlite3", sqlite_policy=SQLitePolicyFixture())
    reference = PreparedFixture(_NOW)
    publication.publish(reference, reference.st_evidence)
    before = (tmp_path / "company_st.sqlite3").read_bytes()
    events = []

    def fetch():
        pytest.fail("same-day calendar must not depend on another supplier request")

    assert publication.calendar(_NOW.date(), fetch=fetch, progress=events.append) == reference.open_dates
    assert [(event.component, event.status) for event in events] == [("calendar", "reused")]
    assert (tmp_path / "company_st.sqlite3").read_bytes() == before


@pytest.mark.parametrize("cache", ("missing", "yesterday", "future", "corrupt", "hash_conflict", "empty_calendar"))
def test_missing_stale_or_invalid_calendar_requires_supplier(tmp_path, cache):
    publication = SQLiteReferenceIndex(tmp_path / "company_st.sqlite3", sqlite_policy=SQLitePolicyFixture())
    reference = PreparedFixture(_NOW)
    if cache != "missing":
        offset = -1 if cache == "yesterday" else 1 if cache == "future" else 0
        seed = PreparedFixture(_NOW + timedelta(days=offset))
        publication.publish(seed, seed.st_evidence)
    path = tmp_path / "company_st.sqlite3"
    if cache == "corrupt":
        path.write_text("{", encoding="utf-8")
    elif cache in {"hash_conflict", "empty_calendar"}:
        with SQLiteSession(path) as connection, SQLiteTransaction(connection):
            connection.run(
                "UPDATE reference_publication SET content_hash=zeroblob(32)"
                if cache == "hash_conflict"
                else "DELETE FROM trading_calendar"
            )
    events, calls = [], []

    def fetch():
        calls.append(True)
        return reference.open_dates

    assert publication.calendar(_NOW.date(), fetch=fetch, progress=events.append) == reference.open_dates
    assert calls == [True]
    assert [event.status for event in events] == ["running", "complete"]
    assert bool(events[0].failure) == (cache in {"corrupt", "hash_conflict", "empty_calendar"})


def test_expired_calendar_does_not_hide_timeout_or_replace_previous_publication(tmp_path):
    publication = SQLiteReferenceIndex(tmp_path / "company_st.sqlite3", sqlite_policy=SQLitePolicyFixture())
    seed = PreparedFixture(_NOW - timedelta(days=1))
    publication.publish(seed, seed.st_evidence)
    before = (tmp_path / "company_st.sqlite3").read_bytes()

    def fetch():
        raise AkshareCalendarTimeoutError(30)

    with pytest.raises(AkshareCalendarTimeoutError):
        publication.calendar(_NOW.date(), fetch=fetch, progress=None)
    assert (tmp_path / "company_st.sqlite3").read_bytes() == before


def test_publications_pin_versions_and_preserve_supplier_check_date(tmp_path):
    index = SQLiteReferenceIndex(tmp_path / "company_st.sqlite3", sqlite_policy=SQLitePolicyFixture())
    source = HistoryStEvidence("600001", (_NOW - timedelta(days=30)).date(), "ever_st")
    index.merge_st((source,))
    first = replace(PreparedFixture(_NOW), st_evidence=(replace(source, checked_on=_NOW.date()),))
    index.publish(first, (source,))
    next_day = _NOW + timedelta(days=1)
    second = replace(
        PreparedFixture(next_day),
        official_universe=(replace(first.official_universe[0], name="新名称"),),
        st_evidence=(replace(source, checked_on=next_day.date()),),
    )
    index.publish(second, (source,))
    index.merge_st((HistoryStEvidence(source.code, next_day.date(), "clear"),), (source,))
    assert index.read_st() == (source,)
    assert index.read(first.identity) == first
    assert index.read() == second
    assert not (tmp_path / "inputs.json").exists()


def test_same_day_republish_keeps_first_publication_time(tmp_path):
    index = SQLiteReferenceIndex(tmp_path / "company_st.sqlite3", sqlite_policy=SQLitePolicyFixture())
    first = PreparedFixture(_NOW)
    index.publish(first, first.st_evidence)
    later = replace(first, checked_at=_NOW + timedelta(minutes=5))
    index.publish(later, later.st_evidence)
    assert index.read() == first
    assert index.identity() == first.identity


def test_failed_member_insert_rolls_back_publication_and_current_pointer(tmp_path, monkeypatch):
    index = SQLiteReferenceIndex(tmp_path / "company_st.sqlite3", sqlite_policy=SQLitePolicyFixture())
    first = PreparedFixture(_NOW)
    index.publish(first, first.st_evidence)
    second = PreparedFixture(_NOW + timedelta(days=1))
    write = SQLiteConnection.run_many

    def reject_member(connection, statement, parameters):
        result = write(connection, statement, parameters)
        if statement.startswith("INSERT INTO reference_member"):
            raise sqlite3.IntegrityError("fixture_member_commit_failed")
        return result

    with monkeypatch.context() as patch:
        patch.setattr(SQLiteConnection, "run_many", reject_member)
        with pytest.raises(ValueError, match="unavailable"):
            index.publish(second, second.st_evidence)
    assert index.read() == first
    with pytest.raises(ValueError, match="missing"):
        index.read(second.identity)


def test_cross_security_member_is_rejected_by_foreign_key(tmp_path):
    index = SQLiteReferenceIndex(tmp_path / "company_st.sqlite3", sqlite_policy=SQLitePolicyFixture())
    reference = PreparedFixture(_NOW)
    index.publish(reference, reference.st_evidence)
    with SQLiteSession(index.path, SQLiteConnectionOptions(foreign_keys=True)) as connection:
        with pytest.raises(sqlite3.IntegrityError):
            connection.run("UPDATE reference_member SET code='600002'")


def test_old_st_schema_is_not_accepted_as_reference_database(tmp_path):
    path = tmp_path / "company_st.sqlite3"
    with SQLiteSession(path) as connection:
        connection.run("CREATE TABLE st_evidence(code TEXT,checked_on TEXT,status TEXT)")
        connection.run("PRAGMA user_version=1")
    original = path.read_bytes()
    index = SQLiteReferenceIndex(path, sqlite_policy=SQLitePolicyFixture())
    with pytest.raises(ReferenceDatabaseIncompatibleError, match="reference_database_incompatible") as failure:
        index.read_st()
    assert isinstance(failure.value.__cause__, sqlite3.DatabaseError)
    assert str(failure.value.__cause__) == "sqlite_schema_unsupported"
    assert path.read_bytes() == original
    path.unlink()
    reference = PreparedFixture(_NOW)
    index.merge_st(reference.st_evidence)
    index.publish(reference, reference.st_evidence)
    assert index.read_st() == reference.st_evidence


def test_reference_database_lock_is_not_reported_as_incompatible(tmp_path):
    path = tmp_path / "company_st.sqlite3"
    index = SQLiteReferenceIndex(path, sqlite_policy=replace(SQLitePolicyFixture(), connection_timeout_seconds=0.05))
    index.merge_st(PreparedFixture(_NOW).st_evidence)
    with SQLiteSession(path) as holder, SQLiteTransaction(holder, exclusive=True):
        with pytest.raises(ValueError, match="reference_database_unavailable") as failure:
            index.read_st()
    assert type(failure.value) is ValueError
    assert isinstance(failure.value.__cause__, sqlite3.OperationalError)
