"""One SQLite owner for ST collection and immutable market reference publications."""

from __future__ import annotations

import sqlite3
from collections.abc import Callable, Iterator
from contextlib import closing, contextmanager
from dataclasses import replace
from datetime import date, datetime
from pathlib import Path
from typing import Literal, cast
from zoneinfo import ZoneInfo

from trader.download.application.prepare_reference import (
    ReferenceCalendarProgress,
    ReferenceCalendarSourceError,
    ReferenceDatabaseIncompatibleError,
    ReferenceStEvidenceChangedError,
)
from trader.download.domain.exchange_calendar import PREDICTION_CALENDAR_SESSIONS, FutureSessionCount, PreservesCalendar
from trader.download.domain.history_reference import HistoryStEvidence
from trader.download.domain.prepared_reference import PreparedReference, PreparedReferenceObservation
from trader.download.domain.security_master import ListedSecurity, ListingBoard
from trader.download.infra.reference_schema import REFERENCE_SCHEMA
from trader.infra.serialization.canonical_codec import CanonicalDigest
from trader.infra.sqlite_codec import DecodeDate, DecodeHash, DecodeTime, EncodeDate, EncodeHash, EncodeTime
from trader.infra.sqlite_connection import (
    EnsureSQLiteSchema,
    OpenSQLiteConnection,
    SQLiteConnection,
    SQLiteConnectionOptions,
    SQLiteTransaction,
)
from trader.infra.sqlite_policy import SQLiteIoPolicy

_SHANGHAI = ZoneInfo("Asia/Shanghai")


class SQLiteReferenceIndex:
    def __init__(self, path: Path, *, sqlite_policy: SQLiteIoPolicy) -> None:
        self._sqlite_policy = sqlite_policy
        self.path = path

    @contextmanager
    def _connection(
        self, *, mode: Literal["read", "write", "publish"] = "read", cancel_requested: Callable[[], bool] | None = None
    ) -> Iterator[SQLiteConnection]:
        if self.path.is_symlink() or self.path.parent.is_symlink():
            raise ValueError("reference_path_unsafe")
        write = mode != "read"
        if write:
            self.path.parent.mkdir(parents=True, exist_ok=True)
        try:
            options = SQLiteConnectionOptions(read_only=not write, foreign_keys=True, journal_mode="DELETE" if mode == "publish" else None)
            with closing(OpenSQLiteConnection(
                self.path, options, cancel_requested=cancel_requested, sqlite_policy=self._sqlite_policy,
            )) as connection, SQLiteTransaction(connection, immediate=mode == "write", exclusive=mode == "publish"):
                EnsureSQLiteSchema(
                    connection,
                    REFERENCE_SCHEMA,
                    allow_create=write,
                    exact=True,
                )
                yield connection
        except sqlite3.Error as exc:
            if str(exc) == "sqlite_schema_unsupported":
                raise ReferenceDatabaseIncompatibleError("reference_database_incompatible") from exc
            raise ValueError("reference_database_unavailable") from exc

    def read_st(self) -> tuple[HistoryStEvidence, ...]:
        if not self.path.is_file():
            return ()
        with self._connection() as connection:
            return _current_st(connection)

    def merge_st(
        self, incoming: tuple[HistoryStEvidence, ...], observed: tuple[HistoryStEvidence, ...] = (),
        *, requested_codes_only: bool = False,
    ) -> tuple[HistoryStEvidence, ...]:
        if len({item.code for item in incoming}) != len(incoming):
            raise ValueError("reference_st_duplicate")
        with self._connection(mode="write") as connection:
            existing = _current_st(connection, tuple(item.code for item in incoming) if requested_codes_only else None)
            merged = {item.code: item for item in existing}
            baseline = {item.code: item for item in observed}
            changed = []
            for item in incoming:
                if baseline.get(item.code) == item:
                    continue
                previous = merged.get(item.code)
                if previous is not None and not _incoming_wins(previous, item, baseline.get(item.code)):
                    continue
                merged[item.code] = item
                changed.append(item)
            _insert_st(connection, tuple(changed))
            connection.run_many(
                "INSERT INTO security_st_current VALUES(?,?) ON CONFLICT(code) DO UPDATE SET st_id=excluded.st_id",
                ((item.code, EncodeHash(CanonicalDigest(item))) for item in changed),
            )
            return tuple(sorted(merged.values(), key=lambda item: item.code))

    def publish(
        self, reference: PreparedReference, evidence: tuple[HistoryStEvidence, ...], *,
        completion_clock: Callable[[], datetime] | None = None,
    ) -> PreparedReference:
        source = tuple(sorted(evidence, key=lambda item: item.code))
        projected = tuple(replace(item, checked_on=reference.checked_at.date()) for item in source)
        if projected != reference.st_evidence or any(item.checked_on > reference.checked_at.date() for item in source):
            raise ValueError("reference_st_publication_conflict")
        # A reused permanent exclusion retains its original supplier check date.
        if any(item.status != "ever_st" and item.checked_on != reference.checked_at.date() for item in source):
            raise ValueError("reference_st_publication_stale")
        calendar_hash = EncodeHash(CanonicalDigest(reference.open_dates))
        with self._connection(mode="publish" if completion_clock is not None else "write") as connection:
            current = {item.code: item for item in _current_st(connection)}
            checked = tuple(current.get(item.code, item) for item in source)
            if checked != source:
                if any(old.status == "ever_st" and new.status != "ever_st" for old, new in zip(source, checked, strict=True)):
                    raise ValueError("reference_st_publication_conflict")
                raise ReferenceStEvidenceChangedError(checked)
            existing = connection.run(
                "SELECT 1 FROM reference_publication WHERE publication_id=?", (reference.identity,)
            ).fetchone()
            if existing is not None:
                previous = _read(connection, reference.identity)
                if previous is None or replace(reference, checked_at=previous.checked_at) != previous:
                    raise ValueError("reference_publication_hash_conflict")
                _activate_reference(connection, reference, calendar_hash, completion_clock)
                return previous
            connection.run_many(
                "INSERT OR IGNORE INTO security VALUES(?,?,?,?,?,?,?,?)",
                (
                    (
                        EncodeHash(item.content_hash),
                        item.code,
                        item.name,
                        item.board,
                        EncodeDate(item.listed_on),
                        EncodeDate(item.delisted_on) if item.delisted_on else None,
                        item.source_version,
                        EncodeHash(item.content_hash),
                    )
                    for item in reference.official_universe
                ),
            )
            _insert_st(connection, source)
            connection.run(
                "INSERT OR IGNORE INTO calendar_version VALUES(?,?,?,?,?)",
                (
                    calendar_hash,
                    calendar_hash,
                    EncodeDate(reference.open_dates[0]),
                    EncodeDate(reference.open_dates[-1]),
                    len(reference.open_dates),
                ),
            )
            for start in range(0, len(reference.open_dates), 256):
                dates = reference.open_dates[start : start + 256]
                connection.run(
                    "INSERT OR IGNORE INTO trading_calendar VALUES" + ",".join("(?,?)" for _ in dates),
                    tuple(value for day in dates for value in (calendar_hash, EncodeDate(day))),
                )
            connection.run(
                "INSERT INTO reference_publication VALUES(?,?,?,?,?,?)",
                (
                    reference.identity,
                    EncodeHash(reference.identity),
                    EncodeTime(reference.checked_at),
                    calendar_hash,
                    reference.industry_version,
                    len(reference.official_universe),
                ),
            )
            connection.run_many(
                "INSERT INTO reference_member VALUES(?,?,?,?)",
                (
                    (
                        reference.identity,
                        security.code,
                        EncodeHash(security.content_hash),
                        EncodeHash(CanonicalDigest(st)),
                    )
                    for security, st in zip(reference.official_universe, source, strict=True)
                ),
            )
            if _read(connection, reference.identity) != reference:
                raise ValueError("reference_publication_hash_conflict")
            _activate_reference(connection, reference, calendar_hash, completion_clock)
            return reference

    def read(self, publication_id: str | None = None) -> PreparedReference | None:
        if not self.path.is_file():
            if publication_id is not None:
                raise ValueError("reference_publication_missing")
            return None
        with self._connection() as connection:
            return _read(connection, publication_id)

    def read_as_of(self, cutoff: datetime) -> PreparedReferenceObservation | None:
        """Historical studies require a completed observation on an open trading day."""
        captured = self.read_completed(cutoff)
        if captured is None:
            return None
        result, _ = captured
        return result if result.completed_at.date() in result.reference.open_dates else None

    def read_completed(
        self, cutoff: datetime, *, cancel_requested: Callable[[], bool] | None = None,
    ) -> tuple[PreparedReferenceObservation, tuple[HistoryStEvidence, ...]] | None:
        """Read the completed same-day publication and its own ST sources, including on holidays."""
        if cutoff.utcoffset() is None:
            raise ValueError("reference_observation_time_invalid")
        local = cutoff.astimezone(_SHANGHAI)
        start = local.replace(hour=0, minute=0, second=0, microsecond=0)
        if not self.path.is_file():
            return None
        with self._connection(cancel_requested=cancel_requested) as connection:
            observed = connection.run(
                "SELECT publication_id,completed_at FROM reference_observation "
                "WHERE completed_at BETWEEN ? AND ? ORDER BY completed_at DESC LIMIT 1",
                (EncodeTime(start), EncodeTime(local)),
            ).fetchone()
            if observed is None:
                return None
            publication = _read_publication(connection, cast(str, observed[0]))
            if publication is None:
                raise ValueError("reference_publication_missing")
            reference, sources = publication
            return PreparedReferenceObservation(reference, DecodeTime(observed[1])), sources

    def identity(self, *, cancel_requested: Callable[[], bool] | None = None) -> str | None:
        if cancel_requested is not None and cancel_requested():
            raise InterruptedError("reference_observation_cancelled")
        if not self.path.is_file():
            return None
        with self._connection(cancel_requested=cancel_requested) as connection:
            row = connection.run(
                "SELECT p.publication_id,p.content_hash FROM reference_current c "
                "JOIN reference_publication p USING(publication_id) WHERE c.singleton=1"
            ).fetchone()
            if cancel_requested is not None and cancel_requested():
                raise InterruptedError("reference_observation_cancelled")
            if row is None:
                return None
            if row[0] != DecodeHash(row[1]):
                raise ValueError("reference_publication_hash_conflict")
            return cast(str, row[0])

    def calendar(
        self,
        checked_on: date,
        *,
        fetch: Callable[[], tuple[date, ...]],
        progress: Callable[[ReferenceCalendarProgress], None] | None,
        source: str | None = None,
    ) -> tuple[date, ...]:
        if source is not None and not source.strip():
            raise ValueError("reference_calendar_source_invalid")
        failure = ""
        try:
            reference = self.read()
        except (OSError, ValueError):
            reference = None
            failure = "calendar:reference_cache_invalid"
        cached = reference.open_dates if reference is not None and reference.checked_at.date() == checked_on else ()
        reused = FutureSessionCount(cached, checked_on) >= PREDICTION_CALENDAR_SESSIONS
        sources = (source,) if source is not None else ()
        if progress is not None:
            progress(ReferenceCalendarProgress("reused" if reused else "running", sources, failure))
        if reused:
            return cached
        retained = ""
        try:
            dates = fetch()
        except (TimeoutError, ConnectionError, ReferenceCalendarSourceError) as exc:
            if not cached:
                raise
            if isinstance(exc, ReferenceCalendarSourceError):
                retained = "calendar:refresh_unavailable"
            else:
                retained = "calendar:timeout" if isinstance(exc, TimeoutError) else "calendar:connection_failed"
            dates = cached
        else:
            if cached and not PreservesCalendar(dates, cached):
                retained = "calendar:coverage_reduced" if not dates or dates[-1] < cached[-1] else "calendar:conflict"
                dates = cached
        if progress is not None:
            progress(ReferenceCalendarProgress("reused" if retained else "complete", sources, retained))
        return dates


def _activate_reference(
    connection: SQLiteConnection, reference: PreparedReference, calendar_hash: bytes,
    completion_clock: Callable[[], datetime] | None,
) -> None:
    # The content is verified and competing readers and writers have left. The
    # effective instant and pointer become visible together only if commit succeeds.
    completed_at = completion_clock() if completion_clock is not None else None
    if completed_at is not None:
        if completed_at.utcoffset() is None or completed_at < reference.checked_at:
            raise ValueError("reference_observation_time_invalid")
        completed_at = completed_at.astimezone(_SHANGHAI)
        if completed_at.date() != reference.checked_at.date():
            completed_at = None
    current = connection.run(
        "SELECT p.checked_at,p.calendar_id FROM reference_current c "
        "JOIN reference_publication p USING(publication_id) WHERE c.singleton=1"
    ).fetchone()
    if current is not None:
        prior_day = DecodeTime(current[0]).date()
        if prior_day > reference.checked_at.date():
            raise ValueError("reference_observation_time_conflict")
        # A parallel preparation might already have published the longer year-end calendar.
        if prior_day == reference.checked_at.date() and current[1] != calendar_hash:
            prior_days = _read_calendar(connection, current[1])
            if reference.open_dates[-1] < prior_days[-1]:
                raise ValueError("reference_calendar_regression")
            if not PreservesCalendar(reference.open_dates, prior_days):
                raise ValueError("reference_calendar_conflict")
    if completed_at is not None:
        captured = EncodeTime(completed_at)
        latest = connection.run(
            "SELECT completed_at,publication_id FROM reference_observation ORDER BY completed_at DESC LIMIT 1"
        ).fetchone()
        if latest is None or captured > latest[0]:
            connection.run("INSERT INTO reference_observation VALUES(?,?)", (captured, reference.identity))
        elif captured < latest[0] or latest[1] != reference.identity:
            raise ValueError("reference_observation_time_conflict")
    connection.run(
        "INSERT INTO reference_current VALUES(1,?) "
        "ON CONFLICT(singleton) DO UPDATE SET publication_id=excluded.publication_id",
        (reference.identity,),
    )


def _insert_st(connection: SQLiteConnection, evidence: tuple[HistoryStEvidence, ...]) -> None:
    connection.run_many(
        "INSERT OR IGNORE INTO security_st_evidence VALUES(?,?,?,?,?)",
        (
            (
                EncodeHash(CanonicalDigest(item)),
                item.code,
                EncodeDate(item.checked_on),
                item.status,
                EncodeHash(CanonicalDigest(item)),
            )
            for item in evidence
        ),
    )


def _evidence(row: sqlite3.Row) -> HistoryStEvidence:
    item = HistoryStEvidence(row[0], DecodeDate(row[1]), cast(Literal["ever_st", "clear", "unknown"], row[2]))
    if CanonicalDigest(item) != DecodeHash(row[3]) or row[3] != row[4]:
        raise ValueError("reference_st_hash_conflict")
    return item


def _current_st(connection: SQLiteConnection, codes: tuple[str, ...] | None = None) -> tuple[HistoryStEvidence, ...]:
    projection = (
        "SELECT e.code,e.checked_date,e.st_status,e.content_hash,e.st_id "
        "FROM security_st_current c JOIN security_st_evidence e ON c.code=e.code AND c.st_id=e.st_id"
    )
    evidence: list[HistoryStEvidence] = []
    batches = ((),) if codes is None else tuple(codes[start:start + 256] for start in range(0, len(codes), 256))
    for batch in batches:
        where = " WHERE c.code IN (" + ",".join("?" for _ in batch) + ")" if batch else ""
        rows = tuple(_evidence(row) for row in connection.run(projection + where + " ORDER BY c.code", batch))
        if len(rows) != connection.run("SELECT COUNT(*) FROM security_st_current c" + where, batch).require_one()[0]:
            raise ValueError("reference_st_member_missing")
        evidence.extend(rows)
    return tuple(evidence)


def _incoming_wins(
    previous: HistoryStEvidence, incoming: HistoryStEvidence, observed: HistoryStEvidence | None
) -> bool:
    if previous.status == "ever_st":
        return False
    if incoming.status == "ever_st" or incoming.checked_on > previous.checked_on:
        return True
    return incoming.checked_on == previous.checked_on and (previous == observed or incoming.status == "unknown")


def _read(connection: SQLiteConnection, publication_id: str | None) -> PreparedReference | None:
    publication = _read_publication(connection, publication_id)
    return publication[0] if publication is not None else None


def _read_publication(
    connection: SQLiteConnection, publication_id: str | None,
) -> tuple[PreparedReference, tuple[HistoryStEvidence, ...]] | None:
    if publication_id is None:
        current = connection.run("SELECT publication_id FROM reference_current WHERE singleton=1").fetchone()
        if current is None:
            return None
        publication_id = current[0]
    row = connection.run(
        "SELECT content_hash,checked_at,calendar_id,industry_version,security_count "
        "FROM reference_publication WHERE publication_id=?",
        (publication_id,),
    ).fetchone()
    if row is None:
        raise ValueError("reference_publication_missing")
    checked_at = DecodeTime(row[1])
    securities = tuple(
        ListedSecurity(
            item[0],
            item[1],
            cast(ListingBoard, item[2]),
            DecodeDate(item[3]),
            DecodeDate(item[4]) if item[4] is not None else None,
            item[5],
        )
        for item in connection.run(
            "SELECT s.code,s.name,s.board,s.listed_date,s.delisted_date,s.source_version "
            "FROM reference_member m JOIN security s ON m.code=s.code AND m.security_id=s.security_id "
            "WHERE m.publication_id=? ORDER BY m.code",
            (publication_id,),
        )
    )
    members = connection.run(
        "SELECT m.security_id,s.content_hash FROM reference_member m JOIN security s USING(security_id) "
        "WHERE m.publication_id=? ORDER BY m.code",
        (publication_id,),
    ).fetchall()
    if (
        len(securities) != row[4]
        or tuple(EncodeHash(item.content_hash) for item in securities) != tuple(item[0] for item in members)
        or any(item[0] != item[1] for item in members)
    ):
        raise ValueError("reference_security_hash_conflict")
    source_evidence = tuple(
        _evidence(item)
        for item in connection.run(
            "SELECT e.code,e.checked_date,e.st_status,e.content_hash,e.st_id "
            "FROM reference_member m JOIN security_st_evidence e ON m.code=e.code AND m.st_id=e.st_id "
            "WHERE m.publication_id=? ORDER BY m.code",
            (publication_id,),
        )
    )
    if any(
        item.checked_on > checked_at.date() or item.status != "ever_st" and item.checked_on != checked_at.date()
        for item in source_evidence
    ):
        raise ValueError("reference_st_publication_stale")
    evidence = tuple(replace(item, checked_on=checked_at.date()) for item in source_evidence)
    dates = _read_calendar(connection, row[2])
    reference = PreparedReference(securities, evidence, checked_at, dates, row[3])
    if reference.identity != publication_id or reference.identity != DecodeHash(row[0]):
        raise ValueError("reference_publication_hash_conflict")
    return reference, source_evidence


def _read_calendar(connection: SQLiteConnection, calendar_id: bytes) -> tuple[date, ...]:
    dates = tuple(
        DecodeDate(item[0])
        for item in connection.run(
            "SELECT trade_date FROM trading_calendar WHERE calendar_id=? ORDER BY trade_date",
            (calendar_id,),
        )
    )
    calendar = connection.run(
        "SELECT content_hash,first_trade_date,last_trade_date,session_count FROM calendar_version WHERE calendar_id=?",
        (calendar_id,),
    ).fetchone()
    if (
        not dates
        or calendar is None
        or calendar[0] != calendar_id
        or EncodeHash(CanonicalDigest(dates)) != calendar_id
        or (EncodeDate(dates[0]), EncodeDate(dates[-1]), len(dates)) != tuple(calendar)[1:]
    ):
        raise ValueError("reference_calendar_invalid")
    return dates


__all__ = ["SQLiteReferenceIndex"]
