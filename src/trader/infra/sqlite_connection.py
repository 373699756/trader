"""Thread-owned SQLite connections and explicit, bounded transaction lifetimes."""

from __future__ import annotations

import re
import sqlite3
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, replace
from functools import lru_cache
from itertools import islice
from math import isfinite
from pathlib import Path
from time import monotonic, sleep
from types import TracebackType
from typing import Literal, TypeAlias, cast

from trader.infra.sqlite_observation import CurrentSqliteObservation, ObserveSqliteConnection, ObserveSqliteStatement
from trader.infra.sqlite_policy import SqliteIoPolicy

SqliteParameter: TypeAlias = str | int | float | bytes | None
SqliteParameters: TypeAlias = Sequence[object] | Mapping[str, object]
_BoundParameters: TypeAlias = tuple[SqliteParameter, ...] | dict[str, SqliteParameter]


class SqliteResult:
    """A bounded cursor view; driver handles never leave this module."""

    def __init__(self, cursor: sqlite3.Cursor, policy: SqliteIoPolicy | None = None, *, rowcount: int | None = None) -> None:
        self._cursor = cursor
        self._policy = policy
        self._rowcount = rowcount

    @property
    def rowcount(self) -> int:
        return self._cursor.rowcount if self._rowcount is None else self._rowcount

    def fetchone(self) -> sqlite3.Row | None:
        return cast(sqlite3.Row | None, self._cursor.fetchone())

    def require_one(self) -> sqlite3.Row:
        row = self.fetchone()
        if row is None:
            raise sqlite3.DatabaseError("sqlite_required_row_missing")
        return row

    def fetchall(self) -> list[sqlite3.Row]:
        return list(self) if self._policy is not None else self._cursor.fetchall()

    def fetchmany(self, size: int) -> list[sqlite3.Row]:
        if size < 1:
            raise ValueError("sqlite_batch_size_invalid")
        if self._policy is None:
            return self._cursor.fetchmany(size)
        rows: list[sqlite3.Row] = []
        while len(rows) < size:
            batch = self._cursor.fetchmany(min(size - len(rows), self._policy.read_window_rows))
            if not batch:
                break
            rows.extend(batch)
        return rows

    def fetch_values(self, size: int) -> list[tuple[SqliteParameter, ...]]:
        """Read positional values without constructing per-row name lookup wrappers."""
        if size < 1:
            raise ValueError("sqlite_batch_size_invalid")
        factory = self._cursor.row_factory
        self._cursor.row_factory = None
        try:
            return cast(list[tuple[SqliteParameter, ...]], self.fetchmany(size))
        finally:
            self._cursor.row_factory = factory

    def __iter__(self) -> Iterator[sqlite3.Row]:
        if self._policy is None:
            yield from self._cursor
        else:
            while rows := self._cursor.fetchmany(self._policy.read_window_rows):
                yield from rows

    def close(self) -> None:
        self._cursor.close()


class SqliteConnection:
    """Thread-owned driver handle exposing bounded statement operations."""

    def __init__(self, driver: sqlite3.Connection, policy: SqliteIoPolicy | None = None) -> None:
        self._driver = driver
        self._policy = policy
        driver.row_factory = sqlite3.Row

    def run(self, sql: str, parameters: SqliteParameters = ()) -> SqliteResult:
        ObserveSqliteStatement()
        return SqliteResult(self._driver.execute(sql, _parameters(parameters)), self._policy)

    def run_many(self, sql: str, parameters: Iterable[SqliteParameters]) -> SqliteResult:
        observation = CurrentSqliteObservation()
        if observation is None and self._policy is None:
            return SqliteResult(self._driver.executemany(sql, (_parameters(row) for row in parameters)))

        def rows(values: Iterable[_BoundParameters]) -> Iterator[_BoundParameters]:
            for row in values:
                if observation is not None:
                    observation.record_statement()
                yield row

        pending = (_parameters(row) for row in parameters)
        if self._policy is None:
            return SqliteResult(self._driver.executemany(sql, rows(pending)))
        # Bound executemany submissions inside the caller's transaction; never commit a chunk.
        cursor = self._driver.cursor()
        count = 0
        submitted = False
        try:
            while batch := tuple(islice(pending, self._policy.transaction_batch_rows)):
                submitted = True
                cursor.executemany(sql, rows(batch))
                count = count + cursor.rowcount if count >= 0 and cursor.rowcount >= 0 else -1
            if not submitted:
                cursor.executemany(sql, ())
                count = cursor.rowcount
            return SqliteResult(cursor, self._policy, rowcount=count)
        except BaseException:
            cursor.close()
            raise

    def checkpoint(self) -> None:
        """Complete the selected WAL checkpoint, or fail without allowing a file replacement."""
        if self._policy is None:
            raise ValueError("sqlite_checkpoint_policy_required")
        row = self.run(f"PRAGMA wal_checkpoint({self._policy.checkpoint_mode})").require_one()
        if row[0] != 0 or row[1] != row[2]:
            raise sqlite3.OperationalError("sqlite_checkpoint_incomplete")

    @property
    def in_transaction(self) -> bool:
        return self._driver.in_transaction

    @property
    def total_changes(self) -> int:
        return self._driver.total_changes

    def observe_statements(self, callback: Callable[[str], None] | None) -> None:
        self._driver.set_trace_callback(callback)

    def observe_progress(self, callback: Callable[[], int] | None, steps: int) -> None:
        self._driver.set_progress_handler(callback, steps)

    def backup_to(self, target: SqliteConnection, *, deadline: float, monotonic: Callable[[], float]) -> None:
        """Copy a consistent snapshot, including committed WAL pages, within a caller-owned deadline."""
        if not isfinite(deadline):
            raise ValueError("sqlite_backup_deadline_invalid")

        def check_progress(status: int, remaining: int, total: int) -> None:
            if monotonic() >= deadline:
                raise TimeoutError("sqlite_backup_deadline_exceeded")

        check_progress(0, 0, 0)
        self._driver.backup(target._driver, pages=256, progress=check_progress, sleep=0.05)

    def close(self) -> None:
        """Close the handle, rolling back any unfinished transaction."""
        self._driver.close()


def _parameters(values: SqliteParameters) -> tuple[SqliteParameter, ...] | dict[str, SqliteParameter]:
    parameters = dict(values) if isinstance(values, Mapping) else tuple(values)
    for value in parameters.values() if isinstance(parameters, dict) else parameters:
        if value is not None and not isinstance(value, (str, int, float, bytes)):
            raise ValueError("sqlite_parameter_type_invalid")
    return cast(tuple[SqliteParameter, ...] | dict[str, SqliteParameter], parameters)


@dataclass(frozen=True)
class SqliteConnectionOptions:
    read_only: bool = False
    timeout_seconds: float = 5.0
    journal_mode: Literal["WAL", "DELETE", "OFF"] | None = None
    foreign_keys: bool = False
    immutable: bool = False
    query_only: bool | None = None
    check_same_thread: bool = True
    page_size: int | None = None
    cache_kib: int | None = None
    mmap_bytes: int | None = None
    temp_mode: Literal["DEFAULT", "FILE", "MEMORY"] | None = None
    durability: Literal["durable", "rebuildable"] = "durable"

    def __post_init__(self) -> None:
        if (
            self.durability not in {"durable", "rebuildable"}
            or self.journal_mode not in {None, "WAL", "DELETE", "OFF"}
            or self.temp_mode not in {None, "DEFAULT", "FILE", "MEMORY"}
            or not isfinite(self.timeout_seconds)
            or self.timeout_seconds < 0
            or self.read_only
            and self.journal_mode is not None
            or self.immutable
            and not self.read_only
            or self.page_size is not None
            and (self.read_only or self.page_size not in (512, 1024, 2048, 4096, 8192, 16384, 32768, 65536))
            or self.cache_kib is not None
            and self.cache_kib < 1
            or self.mmap_bytes is not None
            and self.mmap_bytes < 0
            or self.journal_mode == "OFF"
            and self.durability != "rebuildable"
            or self.durability == "rebuildable"
            and (self.read_only or self.journal_mode != "OFF")
        ):
            raise ValueError("invalid_sqlite_connection_options")


_DEFAULT_OPTIONS = SqliteConnectionOptions()


def _configure_statement(connection: sqlite3.Connection, sql: str) -> sqlite3.Cursor:
    ObserveSqliteStatement()
    return connection.execute(sql)


def _set_journal_mode(connection: sqlite3.Connection, options: SqliteConnectionOptions) -> None:
    deadline = monotonic() + options.timeout_seconds
    try:
        while True:
            remaining = max(0.0, deadline - monotonic())
            _configure_statement(connection, f"PRAGMA busy_timeout={int(remaining * 1000)}")
            try:
                actual = _configure_statement(connection, f"PRAGMA journal_mode={options.journal_mode}").fetchone()[0]
            except sqlite3.OperationalError as exc:
                remaining = deadline - monotonic()
                # SQLite can reject a concurrent journal-mode change without waiting for busy_timeout.
                if str(exc) != "database is locked" or remaining <= 0:
                    raise
                sleep(min(0.01, remaining))
                continue
            if actual.upper() != options.journal_mode:
                raise sqlite3.OperationalError("sqlite_journal_mode_unavailable")
            return
    finally:
        _configure_statement(connection, f"PRAGMA busy_timeout={int(options.timeout_seconds * 1000)}")


def _configure_database(connection: sqlite3.Connection, options: SqliteConnectionOptions) -> None:
    query_only = options.query_only if options.query_only is not None else options.read_only
    if query_only:
        _configure_statement(connection, "PRAGMA query_only=ON")
    if not options.read_only:
        if options.page_size is not None:
            _configure_statement(connection, f"PRAGMA page_size={options.page_size}")
        if options.journal_mode is not None:
            _set_journal_mode(connection, options)
        _configure_statement(connection, "PRAGMA synchronous=FULL" if options.durability == "durable" else "PRAGMA synchronous=OFF")
    if options.foreign_keys:
        _configure_statement(connection, "PRAGMA foreign_keys=ON")


def OpenSqliteConnection(
    path: Path | Literal[":memory:"],
    options: SqliteConnectionOptions = _DEFAULT_OPTIONS,
    *,
    cancel_requested: Callable[[], bool] | None = None,
    statement_trace: Callable[[str], None] | None = None,
    sqlite_policy: SqliteIoPolicy | None = None,
) -> SqliteConnection:
    """Caller closes the handle; immutable is only for offline, unchanging copies."""
    ObserveSqliteConnection()
    if sqlite_policy is not None:
        options = replace(options, timeout_seconds=sqlite_policy.connection_timeout_seconds)
    connection = sqlite3.connect(
        _connection_target(path, options),
        uri=options.read_only,
        timeout=options.timeout_seconds,
        check_same_thread=options.check_same_thread,
        isolation_level=None,
    )
    try:
        _configure_database(connection, options)
        if cancel_requested is not None:
            connection.set_progress_handler(lambda: int(cancel_requested()), 10_000)
        if statement_trace is not None:
            connection.set_trace_callback(statement_trace)
        if options.cache_kib is not None:
            _configure_statement(connection, f"PRAGMA cache_size=-{options.cache_kib}")
        if options.mmap_bytes is not None:
            _configure_statement(connection, f"PRAGMA mmap_size={options.mmap_bytes}")
        if options.temp_mode is not None:
            _configure_statement(connection, f"PRAGMA temp_store={options.temp_mode}")
        return SqliteConnection(connection, sqlite_policy)
    except BaseException:
        connection.close()
        raise


def _connection_target(path: Path | Literal[":memory:"], options: SqliteConnectionOptions) -> Path | str:
    if path == ":memory:":
        if options.read_only:
            raise ValueError("sqlite_memory_database_cannot_be_read_only")
        return path
    elif options.read_only:
        return f"{path.resolve().as_uri()}?mode=ro" + ("&immutable=1" if options.immutable else "")
    else:
        return path


@contextmanager
def SqliteSession(
    path: Path | Literal[":memory:"],
    options: SqliteConnectionOptions = _DEFAULT_OPTIONS,
    *,
    cancel_requested: Callable[[], bool] | None = None,
    statement_trace: Callable[[str], None] | None = None,
    sqlite_policy: SqliteIoPolicy | None = None,
) -> Iterator[SqliteConnection]:
    """Own a connection lifetime; transactions are explicit and never committed on close."""
    connection = OpenSqliteConnection(
        path, options, cancel_requested=cancel_requested, statement_trace=statement_trace, sqlite_policy=sqlite_policy
    )
    try:
        yield connection
    finally:
        connection.close()


class SqliteTransaction:
    """One explicit transaction, optionally spanning methods on a thread-owned session."""

    def __init__(
        self, connection: SqliteConnection, *, immediate: bool = False,
        check_commit_retry: Callable[[], None] | None = None, exclusive: bool = False,
    ) -> None:
        if immediate and exclusive:
            raise ValueError("sqlite_transaction_mode_conflict")
        self._connection = connection
        self._immediate = immediate
        self._begin_statement = "BEGIN EXCLUSIVE" if exclusive else "BEGIN IMMEDIATE" if immediate else "BEGIN"
        self._check_commit_retry = check_commit_retry
        self._is_open = False

    def begin(self) -> None:
        if self._is_open or self._connection.in_transaction:
            raise ValueError("sqlite_nested_transaction")
        self._connection.run(self._begin_statement)
        self._is_open = True

    def commit(self) -> None:
        if not self._is_open:
            raise ValueError("sqlite_transaction_inactive")
        try:
            while True:
                try:
                    self._connection._driver.commit()
                    break
                except sqlite3.OperationalError as exc:
                    # A rollback-journal reader can keep COMMIT busy after a writer
                    # owns its transaction. SQLite permits retrying only COMMIT here.
                    if (self._check_commit_retry is None or not self._immediate or not self._connection.in_transaction
                        or str(exc) != "database is locked"
                        or getattr(exc, "sqlite_errorname", "SQLITE_BUSY") not in {"SQLITE_BUSY", "SQLITE_BUSY_TIMEOUT"}):
                        raise
                    self._check_commit_retry()
        except BaseException:
            self.rollback()
            raise
        self._is_open = False

    def rollback(self) -> None:
        if self._is_open:
            try:
                self._connection._driver.rollback()
            finally:
                self._is_open = False

    def __enter__(self) -> SqliteTransaction:
        self.begin()
        return self

    def __exit__(
        self, exc_type: type[BaseException] | None, exc: BaseException | None, traceback: TracebackType | None
    ) -> None:
        if exc_type is not None:
            self.rollback()
        elif self._is_open:
            self.commit()


@dataclass(frozen=True)
class SqliteSchema:
    """Adapter-owned DDL statements; infrastructure owns their atomic installation."""

    statements: tuple[str, ...]

    def __post_init__(self) -> None:
        if not self.statements or any(
            not statement.strip().upper().startswith("CREATE ") for statement in self.statements
        ):
            raise ValueError("sqlite_schema_requires_create_statements")


@lru_cache(maxsize=128)
def _schema_tokens(statement: str) -> tuple[str, ...]:
    """Reuse DDL tokenization by text while each check reads the current schema."""
    statement = re.sub(r"\bIF\s+NOT\s+EXISTS\b", "", statement, count=1, flags=re.IGNORECASE)
    tokens = re.findall(r"'(?:''|[^'])*'|\"(?:\"\"|[^\"])*\"|\w+|[^\w\s]", statement.rstrip().rstrip(";"))
    return tuple(token if token.startswith(("'", '"')) else token.lower() for token in tokens)


def _validate_schema(connection: SqliteConnection, schema: SqliteSchema, *, exact: bool) -> None:
    """Validate the adapter-owned definitions independently of database numbering."""
    actual = {str(row[0]): str(row[1]) for row in connection.run(
        "SELECT name,sql FROM sqlite_master WHERE sql IS NOT NULL AND name NOT GLOB 'sqlite_*'"
    )}
    expected: set[str] = set()
    for statement in schema.statements:
        match = re.match(
            r"\s*CREATE\s+(?:UNIQUE\s+)?(?:TABLE|INDEX)\s+(?:IF\s+NOT\s+EXISTS\s+)?(\w+)",
            statement,
            re.IGNORECASE,
        )
        if match is None or match[1] not in actual or _schema_tokens(actual[match[1]]) != _schema_tokens(statement):
            raise sqlite3.DatabaseError("sqlite_schema_unsupported")
        expected.add(match[1])
    if exact and set(actual) != expected:
        raise sqlite3.DatabaseError("sqlite_schema_unsupported")


def HasSqliteSchema(
    connection: SqliteConnection,
    schema: SqliteSchema,
    validate: Callable[[SqliteConnection], None] | None = None,
    *,
    exact: bool = False,
) -> bool:
    """Return false only for an uninitialized database; reject incompatible schemas."""
    if connection.run("PRAGMA user_version").require_one()[0] != 0:
        raise sqlite3.DatabaseError("sqlite_schema_unsupported")
    populated = connection.run(
        "SELECT EXISTS(SELECT 1 FROM sqlite_master WHERE name NOT GLOB 'sqlite_*')"
    ).require_one()[0]
    if not populated:
        return False
    _validate_schema(connection, schema, exact=exact)
    if validate is not None:
        validate(connection)
    return True


def EnsureSqliteSchema(
    connection: SqliteConnection,
    schema: SqliteSchema,
    *,
    allow_create: bool = False,
    initialize: Callable[[SqliteConnection], None] | None = None,
    validate: Callable[[SqliteConnection], None] | None = None,
    exact: bool = False,
) -> None:
    """Validate or initialize an empty database inside the caller's transaction when supplied."""
    if HasSqliteSchema(connection, schema, validate, exact=exact):
        return
    if not allow_create:
        raise sqlite3.DatabaseError("sqlite_schema_unsupported")
    if connection.in_transaction:
        _initialize_schema(connection, schema, initialize, validate, exact=exact)
        return
    with SqliteTransaction(connection, immediate=True):
        _initialize_schema(connection, schema, initialize, validate, exact=exact)


def _initialize_schema(
    connection: SqliteConnection,
    schema: SqliteSchema,
    initialize: Callable[[SqliteConnection], None] | None,
    validate: Callable[[SqliteConnection], None] | None,
    *,
    exact: bool,
) -> None:
    if HasSqliteSchema(connection, schema, validate, exact=exact):
        return
    for statement in schema.statements:
        connection.run(statement)
    if initialize is not None:
        initialize(connection)
    if not HasSqliteSchema(connection, schema, exact=exact):
        raise sqlite3.DatabaseError("sqlite_schema_unsupported")
    if validate is not None:
        validate(connection)


def CheckSqliteIntegrity(connection: SqliteConnection) -> None:
    """Check SQLite structural integrity without changing the database."""
    if [tuple(row) for row in connection.run("PRAGMA quick_check")] != [("ok",)]:
        raise sqlite3.DatabaseError("sqlite_integrity_failed")


__all__ = [
    "CheckSqliteIntegrity",
    "EnsureSqliteSchema",
    "HasSqliteSchema",
    "OpenSqliteConnection",
    "SqliteConnection",
    "SqliteConnectionOptions",
    "SqliteParameter",
    "SqliteParameters",
    "SqliteResult",
    "SqliteSchema",
    "SqliteSession",
    "SqliteTransaction",
]
