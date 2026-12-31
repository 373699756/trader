"""Atomic first-wins freeze records with verified canonical bytes."""

from __future__ import annotations

import hashlib
import logging
import sqlite3
import threading
from calendar import monthrange
from collections import OrderedDict
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import AbstractContextManager, contextmanager
from dataclasses import dataclass
from datetime import date, datetime, timezone
from functools import lru_cache
from pathlib import Path
from typing import Literal, TypeAlias, TypeVar

from trader.infra.cache import BoundedLruCache
from trader.infra.cache_contracts import CacheIdentity
from trader.infra.sqlite_codec import DecodeDate, EncodeDate, EncodeHash, EncodeTime
from trader.infra.sqlite_connection import (
    CheckSQLiteIntegrity,
    EnsureSQLiteSchema,
    SQLiteConnection,
    SQLiteConnectionOptions,
    SQLiteSchema,
    SQLiteSession,
    SQLiteTransaction,
)
from trader.infra.sqlite_policy import SQLiteIoPolicy
from trader.recommendation.application.ports.freeze_records import (
    FreezeRecordConflictError,
    FreezeRecordPort,
    FreezeRecordRecoverySummary,
    FreezeRecordUnavailableError,
    InvalidFreezeRecordError,
)
from trader.recommendation.domain.publication.freeze_identity import (
    RETIRED_V5_D25_MODEL_ID,
    CommittedFreezeRecord,
    IsPreviewFreeze,
)
from trader.recommendation.domain.publication.historical_freeze import HistoricalFreezeRecord
from trader.recommendation.domain.publication.models import Strategy
from trader.recommendation.domain.scoring.profile_identity import D25_MODEL_IDS, SCORING_PROFILE_IDS, ScoringProfileId
from trader.recommendation.infra.persistence.freeze_record_codec import (
    CommittedRecordBytes,
    CommittedRecordFromBytes,
    FreezePayloadFieldsError,
)
from trader.recommendation.infra.persistence.historical_freeze_codec import HistoricalRecordFromBytes

FaultInjector = Callable[[str], None]
_Owner: TypeAlias = ScoringProfileId | Literal["shared"]
_Record = TypeVar("_Record", CommittedFreezeRecord, HistoricalFreezeRecord)
_MAX_RECOVERY_PAYLOAD_BYTES = 8 * 1024 * 1024
_SCHEMA = SQLiteSchema(
    (
        "CREATE TABLE freeze_record("
        "strategy TEXT NOT NULL CHECK(strategy IN ('tomorrow','d25')),trade_date INTEGER NOT NULL,"
        "freeze_id TEXT NOT NULL UNIQUE,freeze_hash BLOB NOT NULL CHECK(length(freeze_hash)=32),"
        "record_hash BLOB NOT NULL CHECK(length(record_hash)=32),record_bytes BLOB NOT NULL,"
        "committed_at INTEGER NOT NULL,commit_kind TEXT NOT NULL,"
        "status TEXT NOT NULL CHECK(status IN ('committed','quarantined')),failure_code TEXT,"
        "PRIMARY KEY(strategy,trade_date))",
    ),
)
_GROUPED_SCHEMA = SQLiteSchema(
    (
        "CREATE TABLE freeze_record("
        "strategy TEXT NOT NULL CHECK(strategy='tomorrow'),trade_date INTEGER NOT NULL,"
        "freeze_id TEXT NOT NULL UNIQUE,freeze_hash BLOB NOT NULL CHECK(length(freeze_hash)=32),"
        "record_hash BLOB NOT NULL CHECK(length(record_hash)=32),record_bytes BLOB NOT NULL,"
        "committed_at INTEGER NOT NULL,commit_kind TEXT NOT NULL,"
        "status TEXT NOT NULL CHECK(status IN ('committed','quarantined')),failure_code TEXT,"
        "prediction_target TEXT NOT NULL,PRIMARY KEY(trade_date,prediction_target))",
        "CREATE TABLE tomorrow_profile_day("
        "profile TEXT NOT NULL CHECK(profile IN ('v1','v2','v3','v5')),trade_date INTEGER NOT NULL,"
        "freeze_id TEXT NOT NULL REFERENCES freeze_record(freeze_id),PRIMARY KEY(profile,trade_date))",
    ),
)


@dataclass(frozen=True)
class _FreezeDates:
    dates: tuple[date, ...]


class _HistoryOnly(InvalidFreezeRecordError):
    """Original bytes and row identity verified, but not a current settlement input."""


class SQLiteFreezeRecords:
    """One immutable canonical payload per strategy/day; reads never initialize state."""

    def __init__(
        self,
        path: Path,
        *,
        fault_injector: FaultInjector | None = None,
        cache: BoundedLruCache[object] | None = None,
        wall_clock: Callable[[], datetime] = lambda: datetime.now(timezone.utc), sqlite_policy: SQLiteIoPolicy,
        read_session: Callable[[Path], AbstractContextManager[SQLiteConnection]] | None = None,
        grouped: bool = False,
    ) -> None:
        self._sqlite_policy = sqlite_policy
        self._read_session = read_session
        self._database = path
        self._fault_injector = fault_injector or (lambda _stage: None)
        self._lock = threading.RLock()
        self._history_only: OrderedDict[tuple[object, ...], None] = OrderedDict()
        self._cache = cache
        self._schema = _GROUPED_SCHEMA if grouped else _SCHEMA
        self._wall_clock = wall_clock
        self._cache_source = "freeze:" + hashlib.sha256(str(path.absolute()).encode()).hexdigest()[:24]

    def initialize(self) -> None:
        self._require_writable_profile()
        self._database.parent.mkdir(parents=True, exist_ok=True)
        try:
            if self._database.exists():
                self._validate_current_structure()
            with SQLiteSession(self._database, SQLiteConnectionOptions(journal_mode="WAL"), sqlite_policy=self._sqlite_policy) as connection:
                EnsureSQLiteSchema(
                    connection, self._schema, allow_create=True, exact=True,
                )
        except (OSError, sqlite3.Error) as exc:
            raise FreezeRecordUnavailableError("freeze record initialization failed") from exc

    @contextmanager
    def _connect(self, *, write: bool = False) -> Iterator[SQLiteConnection]:
        try:
            if write:
                self._require_writable_profile()
                self._validate_current_structure()
            session = self._read_session(self._database) if not write and self._read_session is not None else SQLiteSession(
                self._database,
                SQLiteConnectionOptions(
                    read_only=not write,
                    journal_mode="WAL" if write else None,
                ), sqlite_policy=self._sqlite_policy,
            )
            with session as connection:
                EnsureSQLiteSchema(connection, self._schema, exact=True)
                with SQLiteTransaction(connection, immediate=write):
                    yield connection
        except InterruptedError:
            raise
        except (OSError, sqlite3.Error) as exc:
            raise FreezeRecordUnavailableError("freeze database unavailable") from exc

    def _validate_current_structure(self) -> None:
        with SQLiteSession(self._database, SQLiteConnectionOptions(read_only=True), sqlite_policy=self._sqlite_policy) as connection:
            EnsureSQLiteSchema(connection, self._schema, exact=True)

    def _require_writable_profile(self) -> None:
        if self._schema is _GROUPED_SCHEMA:
            raise FreezeRecordUnavailableError("grouped Tomorrow history is read-only")

    def commit(self, record: CommittedFreezeRecord) -> None:
        if not isinstance(record, CommittedFreezeRecord):
            raise ValueError("history is read-only and cannot be committed")
        if IsPreviewFreeze(record.freeze):
            raise ValueError("preview freezes cannot be written to formal records")
        if ("score_model_id", RETIRED_V5_D25_MODEL_ID) in record.freeze.input_versions:
            raise InvalidFreezeRecordError("retired V5 D25 freezes are read-only", record.payload_hash)
        payload = CommittedRecordBytes(record)
        digest = _bounded_digest(payload)
        try:
            record = CommittedRecordFromBytes(payload)
        except (ValueError, TypeError, UnicodeError) as exc:
            raise FreezeRecordUnavailableError("freeze payload invalid") from exc
        if record.strategy.value not in ("tomorrow", "d25"):
            raise ValueError("only scored strategies have formal records")
        with self._lock, self._connect(write=True) as connection:
            if self._cache is not None:
                self._cache.discard_scope("published_date_index", self._cache_source)
            row = connection.run(
                "SELECT * FROM freeze_record WHERE strategy=? AND trade_date=?",
                (record.strategy.value, EncodeDate(record.trade_date)),
            ).fetchone()
            if row is not None:
                self._load_record(row)
                if row["record_hash"] != digest or bytes(row["record_bytes"]) != payload:
                    raise FreezeRecordConflictError("freeze record is already committed with different content")
                return
            # FreezeItem validates supplied triples. Require them for every new prediction target seat.
            if record.freeze.prediction_close_key is not None and any(
                item.selected and (item.downside_probability is None or item.neutral_probability is None)
                for item in record.freeze.items
            ):
                raise InvalidFreezeRecordError("formal seats require all three probabilities", record.payload_hash)
            self._insert(connection, record, payload, digest)
            self._fault_injector("before_commit")
        self._fault_injector("after_commit")

    @staticmethod
    def _insert(
        connection: SQLiteConnection, record: CommittedFreezeRecord, payload: bytes, digest: bytes,
    ) -> None:
        fields = (
            record.strategy.value,
            EncodeDate(record.trade_date),
            record.version,
            EncodeHash(record.payload_hash),
            digest,
            payload,
            EncodeTime(record.committed_at),
            record.commit_kind,
        )
        connection.run("INSERT INTO freeze_record VALUES (?,?,?,?,?,?,?,?,'committed',NULL)", fields)

    def load_tomorrow_profile(self, profile: ScoringProfileId, trade_date: date) -> CommittedFreezeRecord | None:
        row = self._tomorrow_profile_row(profile, trade_date)
        return None if row is None else OwnedFreeze(self._load_record(row), "shared")

    def load_tomorrow_history(self, profile: ScoringProfileId, trade_date: date) -> HistoricalFreezeRecord | None:
        row = self._tomorrow_profile_row(profile, trade_date)
        return None if row is None else OwnedFreeze(self._load_history_record(row), "shared")

    def _tomorrow_profile_row(self, profile: ScoringProfileId, trade_date: date) -> sqlite3.Row | None:
        if not self._database.exists():
            return None
        with self._lock, self._history_connection() as connection:
            return connection.run(
                "SELECT f.* FROM tomorrow_profile_day p JOIN freeze_record f USING(freeze_id) "
                "WHERE p.profile=? AND p.trade_date=? AND f.trade_date=p.trade_date", (profile, EncodeDate(trade_date)),
            ).fetchone()

    def tomorrow_records(self, trade_date: date) -> tuple[CommittedFreezeRecord, ...]:
        if not self._database.exists():
            return ()
        with self._lock, self._history_connection() as connection:
            rows = connection.run(
                "SELECT * FROM freeze_record WHERE trade_date=? AND status='committed' ORDER BY prediction_target",
                (EncodeDate(trade_date),),
            ).fetchall()
        records = []
        for row in rows:
            try:
                record = OwnedFreeze(self._load_record(row), "shared")
                if record is not None:
                    records.append(record)
            except _HistoryOnly:
                continue
            except InvalidFreezeRecordError as exc:
                _report_settlement_skip(Strategy.TOMORROW, trade_date, exc.record_digest, str(exc))
        return tuple(records)

    def list_tomorrow_profile_dates(
        self, profile: ScoringProfileId, *, limit: int, year: int | None, month: int | None,
    ) -> tuple[date, ...]:
        if (year is None) != (month is None) or not 1 <= limit <= 366:
            raise ValueError("invalid Tomorrow profile date range")
        if not self._database.exists():
            return ()
        with self._lock, self._history_connection() as connection:
            clause, parameters = _owner_filter(Strategy.TOMORROW, "shared")
            query = (
                "SELECT p.trade_date FROM tomorrow_profile_day p JOIN freeze_record f USING(freeze_id) "
                "WHERE p.profile=? AND p.trade_date=f.trade_date AND f.status='committed' " + clause
            )
            if year is None or month is None:
                rows = connection.run(query + "ORDER BY p.trade_date DESC LIMIT ?", (profile, *parameters, limit)).fetchall()
            else:
                first = EncodeDate(date(year, month, 1))
                last = EncodeDate(date(year, month, monthrange(year, month)[1]))
                rows = connection.run(
                    query + "AND p.trade_date BETWEEN ? AND ? ORDER BY p.trade_date DESC", (profile, *parameters, first, last),
                ).fetchall()
        return _freeze_dates(rows)

    def load(self, strategy: Strategy, trade_date: date) -> CommittedFreezeRecord | None:
        identity = self._cache_identity("published_recommendation_view", strategy, trade_date.isoformat())
        with self._lock:
            cached = self._cache.get(identity) if self._cache is not None else None
            if cached is not None and isinstance(cached.value, CommittedFreezeRecord):
                return cached.value
            if not self._database.exists():
                return None
            with self._connect() as connection:
                row = connection.run(
                    "SELECT * FROM freeze_record WHERE strategy=? AND trade_date=?",
                    (strategy.value, EncodeDate(trade_date)),
                ).fetchone()
            if row is None:
                return None
            record = self._load_record(row)
            if self._cache is not None:
                self._cache.put(identity, record, data_version=record.version, source_time=record.committed_at)
            return record

    @contextmanager
    def _history_connection(self) -> Iterator[SQLiteConnection]:
        try:
            session = self._read_session(self._database) if self._read_session is not None else SQLiteSession(
                self._database, SQLiteConnectionOptions(read_only=True), sqlite_policy=self._sqlite_policy)
            with session as connection:
                EnsureSQLiteSchema(connection, self._schema, exact=self._schema is _GROUPED_SCHEMA)
                with SQLiteTransaction(connection):
                    yield connection
        except InterruptedError:
            raise
        except (OSError, sqlite3.Error) as exc:
            raise FreezeRecordUnavailableError("freeze history unavailable") from exc

    def load_history(self, strategy: Strategy, trade_date: date) -> HistoricalFreezeRecord | None:
        """Project saved bytes; never initialize, recover, rewrite or adopt a record."""
        with self._lock:
            if not self._database.exists():
                return None
            with self._history_connection() as connection:
                row = connection.run("SELECT * FROM freeze_record WHERE strategy=? AND trade_date=?",
                                     (strategy.value, EncodeDate(trade_date))).fetchone()
            return None if row is None else self._load_history_record(row)

    def list_dates(
        self,
        strategy: Strategy,
        *,
        limit: int = 31,
        year: int | None = None,
        month: int | None = None,
        owner_profile: _Owner | None = None,
    ) -> tuple[date, ...]:
        if (year is None) != (month is None):
            raise ValueError("freeze date month requires both year and month")
        month_start: date | None = None
        month_end: date | None = None
        if year is not None and month is not None:
            month_start = date(year, month, 1)
            month_end = date(year, month, monthrange(year, month)[1])
        elif not 1 <= limit <= 366:
            raise ValueError("freeze date limit must be between 1 and 366")
        date_key = f"{year:04d}-{month:02d}" if year is not None and month is not None else "dates"
        if owner_profile is not None:
            date_key = f"{owner_profile}:{date_key}"
        identity = self._cache_identity("published_date_index", strategy, date_key)
        with self._lock:
            cached = self._cache.get(identity) if self._cache is not None else None
            if cached is not None and isinstance(cached.value, _FreezeDates) and cached.state == "fresh":
                return cached.value.dates if month_start is not None else cached.value.dates[:limit]
            if not self._database.exists():
                return ()
            with self._history_connection() as connection:
                clause, parameters = _owner_filter(strategy, owner_profile)
                if month_start is not None and month_end is not None:
                    rows = connection.run(
                        "SELECT trade_date FROM freeze_record "
                        "WHERE strategy=? AND status='committed' AND trade_date>=? AND trade_date<=? "
                        + clause + "ORDER BY trade_date DESC",
                        (strategy.value, EncodeDate(month_start), EncodeDate(month_end), *parameters),
                    ).fetchall()
                else:
                    rows = connection.run(
                        "SELECT trade_date FROM freeze_record WHERE strategy=? AND status='committed' "
                        + clause + "ORDER BY trade_date DESC LIMIT ?",
                        (strategy.value, *parameters, 366 if self._cache is not None else limit),
                    ).fetchall()
            dates = _freeze_dates(rows)
            if self._cache is not None:
                self._cache.put(identity, _FreezeDates(dates), data_version="freeze_dates", source_time=self._wall_clock())
            return dates if month_start is not None else dates[:limit]

    def list_settlement_dates(
        self, strategy: Strategy, *, after: date | None, limit: int, owner_profile: _Owner | None = None,
    ) -> tuple[date, ...]:
        if not 1 <= limit <= 366:
            raise ValueError("settlement date limit must be between 1 and 366")
        if not self._database.exists():
            return ()
        with self._lock, self._history_connection() as connection:
            clause, parameters = _owner_filter(strategy, owner_profile)
            rows = connection.run(
                "SELECT DISTINCT trade_date FROM freeze_record WHERE strategy=? AND status='committed' "
                "AND trade_date>? " + clause + "ORDER BY trade_date LIMIT ?",
                (strategy.value, EncodeDate(after) if after is not None else 0, *parameters, limit),
            ).fetchall()
        return _freeze_dates(rows)

    def recent_history_hashes(
        self, strategy: Strategy, *, limit: int, grouped_profile: ScoringProfileId | None = None,
        owner_profile: _Owner | None = None,
    ) -> tuple[tuple[date, bytes], ...]:
        """Select the recent outcome window by saved identity before applying its limit."""
        if not 1 <= limit <= 366:
            raise ValueError("freeze date limit must be between 1 and 366")
        if not self._database.exists():
            return ()
        with self._lock, self._history_connection() as connection:
            clause, parameters = _owner_filter(strategy, owner_profile if grouped_profile is None else "shared")
            if grouped_profile is None:
                rows = connection.run(
                    "SELECT trade_date,record_hash FROM freeze_record WHERE strategy=? AND status='committed' "
                    + clause + "ORDER BY trade_date DESC LIMIT ?",
                    (strategy.value, *parameters, limit),
                ).fetchall()
            else:
                rows = connection.run(
                    "SELECT p.trade_date,f.record_hash FROM tomorrow_profile_day p JOIN freeze_record f USING(freeze_id) "
                    "WHERE p.profile=? AND p.trade_date=f.trade_date AND f.status='committed' "
                    + clause + "ORDER BY p.trade_date DESC LIMIT ?",
                    (grouped_profile, *parameters, limit),
                ).fetchall()
        hashes = tuple(row["record_hash"] for row in rows)
        if any(not isinstance(digest, bytes) or len(digest) != 32 for digest in hashes):
            raise FreezeRecordUnavailableError("freeze record hash invalid")
        return tuple(zip(_freeze_dates(rows), hashes, strict=True))

    def _cache_identity(self, dataset: str, strategy: Strategy, trade_date: str) -> CacheIdentity:
        return CacheIdentity(
            dataset,
            self._cache_source,
            strategy.value,
            (),
            trade_date,
            "formal",
            None,
            "immutable",
        )

    def recover(self) -> FreezeRecordRecoverySummary:
        quarantined = 0
        with self._lock, self._connect(write=True) as connection:
            if self._cache is not None:
                self._cache.discard_scope("published_recommendation_view", self._cache_source)
                self._cache.discard_scope("published_date_index", self._cache_source)
            CheckSQLiteIntegrity(connection)
            for row in connection.run("SELECT * FROM freeze_record WHERE status='committed'").fetchall():
                try:
                    self._load_history_record(row)
                except FreezeRecordUnavailableError:
                    connection.run(
                        "UPDATE freeze_record SET status='quarantined',failure_code='payload_invalid' WHERE freeze_id=?",
                        (row["freeze_id"],),
                    )
                    quarantined += 1
        return FreezeRecordRecoverySummary(quarantined=quarantined)

    @staticmethod
    def _load_history_record(row: sqlite3.Row) -> HistoricalFreezeRecord:
        if row["status"] != "committed":
            raise FreezeRecordUnavailableError("freeze record quarantined")
        raw = row["record_bytes"]
        if not isinstance(raw, bytes) or _bounded_digest(raw) != row["record_hash"]:
            raise FreezeRecordUnavailableError("freeze payload hash mismatch")
        try:
            record = HistoricalRecordFromBytes(raw)
        except (ValueError, TypeError, UnicodeError) as exc:
            raise FreezeRecordUnavailableError("historical freeze payload invalid") from exc
        _verify_row_identity(row, record)
        return record

    def _load_record(self, row: sqlite3.Row) -> CommittedFreezeRecord:
        try:
            if row["status"] != "committed":
                raise FreezeRecordUnavailableError("freeze record quarantined")
            raw = row["record_bytes"]
            if not isinstance(raw, bytes) or _bounded_digest(raw) != row["record_hash"]:
                raise FreezeRecordUnavailableError("freeze payload hash mismatch")
            identity = tuple(row[key] for key in row.keys() if key != "record_bytes")
            with self._lock:
                if identity in self._history_only:
                    raise _HistoryOnly("historical freeze is read-only", row["record_hash"].hex())
            try:
                record = CommittedRecordFromBytes(raw)
            except FreezePayloadFieldsError as exc:
                self._load_history_record(row)
                with self._lock:
                    self._history_only[identity] = None
                    if len(self._history_only) > 512:
                        self._history_only.popitem(last=False)
                raise _HistoryOnly("historical freeze is read-only", row["record_hash"].hex()) from exc
            except (ValueError, TypeError, UnicodeError) as exc:
                raise FreezeRecordUnavailableError("freeze payload invalid") from exc
            _verify_row_identity(row, record)
        except _HistoryOnly:
            raise
        except FreezeRecordUnavailableError as exc:
            digest = row["record_hash"]
            raise InvalidFreezeRecordError(str(exc), digest.hex() if isinstance(digest, bytes) else "invalid") from exc
        return record


def _profile_versions(strategy: Strategy) -> tuple[str, Mapping[ScoringProfileId, str]]:
    # D25 never stored a profile suffix. Only an exact model ID establishes ownership.
    if strategy is Strategy.D25:
        return "score_model_id", D25_MODEL_IDS
    return "scoring_profile", {profile: profile for profile in SCORING_PROFILE_IDS}


def RequireFreezeOwner(record: CommittedFreezeRecord, profile: ScoringProfileId) -> None:
    key, identities = _profile_versions(record.strategy)
    if (key, identities[profile]) not in record.freeze.input_versions:
        raise InvalidFreezeRecordError("freeze record has missing or different scoring profile", record.payload_hash)


def _foreign_versions(strategy: Strategy, owner: _Owner) -> tuple[str, tuple[str, ...]]:
    key, identities = _profile_versions(strategy)
    excluded = tuple(value for profile, value in identities.items() if profile != owner)
    if strategy is Strategy.D25 and owner != "v5":
        excluded += (RETIRED_V5_D25_MODEL_ID,)
    return key, excluded


def _owner_filter(strategy: Strategy, owner: _Owner | None) -> tuple[str, tuple[str | int, ...]]:
    if owner is None:
        return "", ()
    key, excluded = _foreign_versions(strategy, owner)
    # Match only the recorded input version pairs. Malformed rows are still
    # diagnosed by the bounded reader and cannot break unrelated calendar days.
    placeholders = ",".join("?" for _ in excluded)
    return (
        "AND NOT EXISTS (SELECT 1 FROM json_each(CASE "
        "WHEN length(record_bytes)>? THEN NULL "
        "WHEN json_valid(CAST(record_bytes AS TEXT)) THEN CAST(record_bytes AS TEXT) END, "
        "'$.freeze.input_versions') v WHERE CASE WHEN v.type='array' THEN "
        f"json_extract(v.value,'$[0]')=? AND json_extract(v.value,'$[1]') IN ({placeholders}) END) ",
        (_MAX_RECOVERY_PAYLOAD_BYTES, key, *excluded),
    )


def _freeze_dates(rows: Sequence[sqlite3.Row]) -> tuple[date, ...]:
    try:
        return tuple(DecodeDate(row["trade_date"]) for row in rows)
    except ValueError as exc:
        raise FreezeRecordUnavailableError("freeze record date invalid") from exc


def _verify_row_identity(row: sqlite3.Row, record: CommittedFreezeRecord | HistoricalFreezeRecord) -> None:
    if (
            record.strategy.value != row["strategy"]
            or EncodeDate(record.trade_date) != row["trade_date"]
            or record.version != row["freeze_id"]
            or EncodeHash(record.payload_hash) != row["freeze_hash"]
            or EncodeTime(record.committed_at) != row["committed_at"]
            or record.commit_kind != row["commit_kind"]
            or ("prediction_target" in row.keys() and dict(record.freeze.input_versions).get("prediction_target")
                != row["prediction_target"])
        ):
        raise FreezeRecordUnavailableError("freeze record identity mismatch")


def _bounded_digest(payload: bytes) -> bytes:
    if not 0 < len(payload) <= _MAX_RECOVERY_PAYLOAD_BYTES:
        raise FreezeRecordUnavailableError("freeze payload exceeds the bounded limit")
    return hashlib.sha256(payload).digest()


def ReportSettlementHistory(readers: Sequence[FreezeRecordPort], cancelled: Callable[[], bool]) -> None:
    """Count distinct read-only records once across the startup settlement window."""
    skipped: set[str] = set()
    for reader in readers:
        for strategy in (Strategy.TOMORROW, Strategy.D25):
            if cancelled():
                return
            for day in reader.list_dates(strategy, limit=31):
                if cancelled():
                    return
                try:
                    reader.load(strategy, day)
                except _HistoryOnly as exc:
                    skipped.add(exc.record_digest)
                except InvalidFreezeRecordError as exc:
                    _report_settlement_skip(strategy, day, exc.record_digest, str(exc))
    if skipped:
        logging.getLogger(__name__).warning("近期冻结中有 %d 条历史记录仅供查看，已跳过当前结算", len(skipped))


def OwnedFreeze(record: _Record | None, owner: _Owner) -> _Record | None:
    """Keep unscoped historical evidence without assigning it a current profile."""
    if record is None:
        return None
    key, excluded = _foreign_versions(record.strategy, owner)
    if any(name == key and value in excluded for name, value in record.freeze.input_versions):
        if owner == "shared":
            _report_misplaced_profile_freeze(record.trade_date, record.payload_hash)
            return None
        raise InvalidFreezeRecordError("freeze record belongs to a different scoring profile", record.payload_hash)
    return record


@lru_cache(maxsize=512)
def _report_misplaced_profile_freeze(trade_date: date, digest: str) -> None:
    logging.getLogger(__name__).warning("共享历史库含独立档位冻结，已跳过：日期=%s", trade_date)


def LoadSettlementRecord(
    freezes: FreezeRecordPort, strategy: Strategy, trade_date: date, *, owner_profile: _Owner | None = None,
) -> CommittedFreezeRecord | None:
    try:
        record = freezes.load(strategy, trade_date)
        return OwnedFreeze(record, owner_profile) if owner_profile is not None else record
    except _HistoryOnly:
        return None
    except InvalidFreezeRecordError as exc:
        _report_settlement_skip(strategy, trade_date, exc.record_digest, str(exc))
        return None


@lru_cache(maxsize=512)
def _report_settlement_skip(strategy: Strategy, trade_date: date, digest: str, reason: str) -> None:
    # Periodic scans revisit immutable rows. Keep one warning per distinct failure within this window.
    logging.getLogger(__name__).warning(
        "冻结记录校验失败，已跳过结算：策略=%s 日期=%s 原因=%s", strategy.value, trade_date, reason,
    )


__all__ = [
    "LoadSettlementRecord",
    "OwnedFreeze",
    "RequireFreezeOwner",
    "ReportSettlementHistory",
    "SQLiteFreezeRecords",
]
