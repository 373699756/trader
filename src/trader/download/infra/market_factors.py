"""First-writer-wins, point-in-time publications of daily supplemental market fields."""

from __future__ import annotations

import hashlib
import math
import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import date, datetime, time
from pathlib import Path
from struct import Struct
from zoneinfo import ZoneInfo

from trader.infra.sqlite_codec import DecodeTime, EncodeDate, EncodeTime
from trader.infra.sqlite_connection import (
    EnsureSQLiteSchema,
    SQLiteConnection,
    SQLiteConnectionOptions,
    SQLiteSchema,
    SQLiteSession,
    SQLiteTransaction,
)
from trader.infra.sqlite_policy import SQLiteIoPolicy

_SHANGHAI = ZoneInfo("Asia/Shanghai")
_MAX_ROWS = 10_000
_HEADER = Struct(">iqI")


@dataclass(frozen=True, slots=True)
class FactorRow:
    code: str
    values: tuple[float, ...]


@dataclass(frozen=True, slots=True)
class FactorBatch:
    trade_date: date
    source: str
    observed_at: datetime
    rows: tuple[FactorRow, ...]
    provider: str = "tushare"


def _columns(source: str) -> tuple[str, ...]:
    if source == "daily":
        return ("pre_close", "pct_chg", "volume_lots")
    if source == "daily_basic":
        return ("turnover_rate_f", "volume_ratio", "pe_ttm", "pb", "ps_ttm", "float_market_cap")
    if source == "moneyflow":
        return ("net_mf_amount", "buy_sm_amount", "buy_lg_amount", "buy_elg_amount")
    raise ValueError("v8_factor_source_invalid")


def _table(source: str) -> str:
    fields = ", ".join(f"{name} REAL NOT NULL CHECK(typeof({name})='real')" for name in _columns(source))
    return f"""CREATE TABLE {source} (
        trade_date INTEGER NOT NULL,
        code TEXT NOT NULL CHECK(length(code)=6 AND code NOT GLOB '*[^0-9]*'),
        {fields},
        PRIMARY KEY(trade_date, code)
    ) WITHOUT ROWID"""


_SCHEMA = SQLiteSchema((
    f"""CREATE TABLE factor_batch (
        trade_date INTEGER NOT NULL,
        source TEXT NOT NULL CHECK(source IN ('daily','daily_basic','moneyflow')),
        provider TEXT NOT NULL CHECK(provider='tushare' OR (source='daily' AND provider='tencent')),
        observed_at INTEGER NOT NULL,
        row_count INTEGER NOT NULL CHECK(row_count BETWEEN 1 AND {_MAX_ROWS}),
        content_hash BLOB NOT NULL CHECK(length(content_hash)=32),
        PRIMARY KEY(trade_date, source)
    ) WITHOUT ROWID""",
    _table("daily"),
    _table("daily_basic"),
    _table("moneyflow"),
))


def ValidateFactorRow(source: str, row: FactorRow) -> None:
    """Reject missing values. Net flows and valuation multiples may be negative."""
    columns = _columns(source)
    if not isinstance(row.code, str) or len(row.code) != 6 or not row.code.isascii() or not row.code.isdigit():
        raise ValueError("v8_factor_code_invalid")
    values = row.values
    if not isinstance(values, tuple) or len(values) != len(columns):
        raise ValueError("v8_factor_width_invalid")
    if any(type(value) not in (float, int) or not math.isfinite(value) for value in values):
        raise ValueError("v8_factor_number_invalid")
    if (
        (source == "daily" and (values[0] <= 0 or values[1] <= -100 or values[2] <= 0))
        or (source == "daily_basic" and (min(values[:2]) < 0 or values[5] <= 0))
        or (source == "moneyflow" and min(values[1:]) < 0)
    ):
        raise ValueError("v8_factor_range_invalid")


def _key(day: date, source: str) -> tuple[int, str]:
    _columns(source)
    if type(day) is not date or day.weekday() >= 5:
        raise ValueError("v8_factor_day_invalid")
    return EncodeDate(day), source


def _instant(value: datetime) -> int:
    if not isinstance(value, datetime) or value.tzinfo is None or value.utcoffset() is None:
        raise ValueError("v8_factor_time_invalid")
    return EncodeTime(value)


def _validate_provider(source: str, provider: str) -> None:
    if provider != "tushare" and not (source == "daily" and provider == "tencent"):
        raise ValueError("v8_factor_provider_invalid")


def _digest(batch: FactorBatch) -> bytes:
    day, source = _key(batch.trade_date, batch.source)
    _validate_provider(source, batch.provider)
    observed = _instant(batch.observed_at)
    if observed < EncodeTime(datetime.combine(batch.trade_date, time(15), _SHANGHAI)):
        raise ValueError("v8_factor_before_close")
    if not 1 <= len(batch.rows) <= _MAX_ROWS:
        raise ValueError("v8_factor_count_invalid")
    digest = hashlib.sha256(f"{source}:{batch.provider}".encode("ascii"))
    digest.update(_HEADER.pack(day, observed, len(batch.rows)))
    record = Struct(">6s" + "d" * len(_columns(source)))
    previous = ""
    for row in batch.rows:
        ValidateFactorRow(source, row)
        if row.code <= previous:
            raise ValueError("v8_factor_duplicate_code")
        previous = row.code
        # SQLite REAL may read either signed zero back as +0.
        digest.update(record.pack(row.code.encode("ascii"), *(value or 0.0 for value in row.values)))
    return digest.digest()


@dataclass(frozen=True, slots=True)
class _Receipt:
    observed_at: datetime
    count: int
    digest: bytes
    provider: str


def _receipt(connection: SQLiteConnection, day: date, source: str) -> _Receipt | None:
    key = _key(day, source)
    receipt = connection.run(
        "SELECT observed_at,row_count,content_hash,provider FROM factor_batch WHERE trade_date=? AND source=?", key,
    ).fetchone()
    if receipt is None:
        return None
    observed, count, expected, provider = receipt
    _validate_provider(source, provider)
    if type(count) is not int or not 1 <= count <= _MAX_ROWS:
        raise ValueError("v8_factor_count_invalid")
    if type(expected) is not bytes or len(expected) != 32:
        raise ValueError("v8_factor_hash_invalid")
    if type(observed) is not int or observed < EncodeTime(datetime.combine(day, time(15), _SHANGHAI)):
        raise ValueError("v8_factor_time_invalid")
    return _Receipt(DecodeTime(observed), count, expected, provider)


def _read(connection: SQLiteConnection, day: date, source: str) -> FactorBatch | None:
    receipt = _receipt(connection, day, source)
    if receipt is None:
        if connection.run(f"SELECT 1 FROM {source} WHERE trade_date=? LIMIT 1", (EncodeDate(day),)).fetchone():
            raise ValueError("v8_factor_receipt_missing")
        return None
    columns = ",".join(_columns(source))
    result = connection.run(
        f"SELECT code,{columns} FROM {source} WHERE trade_date=? ORDER BY code LIMIT ?",
        (EncodeDate(day), receipt.count + 1),
    )
    rows = tuple(FactorRow(row[0], row[1:]) for row in result)
    if len(rows) != receipt.count:
        raise ValueError("v8_factor_count_mismatch")
    batch = FactorBatch(
        day,
        source,
        receipt.observed_at,
        rows,
        receipt.provider,
    )
    if _digest(batch) != receipt.digest:
        raise ValueError("v8_factor_hash_mismatch")
    return batch


def _database_error(error: sqlite3.Error | OSError) -> ValueError:
    if str(error) == "sqlite_schema_unsupported":
        return ValueError("v8_factor_schema_unsupported")
    return ValueError("v8_factor_database_unavailable")


class MarketFactors:
    """A single independent database. All readers see either all rows of a batch or none."""

    def __init__(self, path: Path, *, sqlite_policy: SQLiteIoPolicy) -> None:
        self._path = path
        self._policy = sqlite_policy

    def _exists(self) -> bool:
        if self._path.is_symlink():
            raise ValueError("v8_factor_path_invalid")
        if not self._path.exists():
            return False
        if not self._path.is_file():
            raise ValueError("v8_factor_database_invalid")
        return True

    @contextmanager
    def _reader(self) -> Iterator[SQLiteConnection | None]:
        try:
            if not self._exists():
                yield None
                return
            options = SQLiteConnectionOptions(read_only=True)
            with SQLiteSession(self._path, options, sqlite_policy=self._policy) as connection:
                with SQLiteTransaction(connection):
                    EnsureSQLiteSchema(connection, _SCHEMA, exact=True)
                    yield connection
        except (sqlite3.Error, OSError) as error:
            raise _database_error(error) from error

    def has_batch(self, day: date, source: str, *, as_of: datetime) -> bool:
        """Check only receipt visibility. The consuming read must independently verify the rows."""
        _key(day, source)
        return not self.missing_batches((day,), (source,), as_of=as_of)

    def missing_batches(
        self, dates: tuple[date, ...], sources: tuple[str, ...], *, as_of: datetime,
    ) -> tuple[tuple[date, str], ...]:
        """Read the whole receipt window from a single consistent SQLite snapshot."""
        cutoff = _instant(as_of)
        missing: list[tuple[date, str]] = []
        with self._reader() as connection:
            for day in dates:
                for source in sources:
                    receipt = _receipt(connection, day, source) if connection is not None else None
                    if receipt is None:
                        missing.append((day, source))
                    elif _instant(receipt.observed_at) > cutoff:
                        raise ValueError("v8_factor_not_visible")
        return tuple(missing)

    def read(self, day: date, source: str, *, as_of: datetime) -> FactorBatch | None:
        _key(day, source)
        cutoff = _instant(as_of)
        with self._reader() as connection:
            batch = _read(connection, day, source) if connection is not None else None
        if batch is not None and _instant(batch.observed_at) > cutoff:
            raise ValueError("v8_factor_not_visible")
        return batch

    def publish(self, batch: FactorBatch) -> bool:
        day, source = _key(batch.trade_date, batch.source)
        if not 1 <= len(batch.rows) <= _MAX_ROWS:
            raise ValueError("v8_factor_count_invalid")
        if any(not isinstance(row.code, str) for row in batch.rows):
            raise ValueError("v8_factor_code_invalid")
        ordered = tuple(sorted(batch.rows, key=lambda row: row.code))
        publication = FactorBatch(
            batch.trade_date,
            source,
            batch.observed_at,
            ordered,
            batch.provider,
        )
        digest = _digest(publication)
        columns = _columns(source)
        placeholders = ",".join("?" for _ in range(2 + len(columns)))
        try:
            create = not self._exists()
            if create:
                self._path.parent.mkdir(parents=True, exist_ok=True)
            with SQLiteSession(self._path, sqlite_policy=self._policy) as connection:
                with SQLiteTransaction(connection, immediate=True):
                    EnsureSQLiteSchema(connection, _SCHEMA, allow_create=create, exact=True)
                    if _read(connection, batch.trade_date, source) is not None:
                        return False
                    connection.run_many(
                        f"INSERT INTO {source}(trade_date,code,{','.join(columns)}) VALUES ({placeholders})",
                        ((day, row.code, *row.values) for row in ordered),
                    )
                    connection.run(
                        "INSERT INTO factor_batch(trade_date,source,provider,observed_at,row_count,content_hash) "
                        "VALUES(?,?,?,?,?,?)",
                        (day, source, batch.provider, _instant(batch.observed_at), len(ordered), digest),
                    )
                    if _read(connection, batch.trade_date, source) != publication:
                        raise ValueError("v8_factor_readback_mismatch")
        except (sqlite3.Error, OSError) as error:
            raise _database_error(error) from error
        return True


__all__ = [
    "FactorBatch",
    "FactorRow",
    "MarketFactors",
    "ValidateFactorRow",
]
