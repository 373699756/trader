"""Bounded read-only SQLite access and DB/WAL identity checks shared by price audits."""

from __future__ import annotations

import math
import sqlite3
import stat
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from pathlib import Path

from trader.infra.sqlite_connection import SQLiteConnection, SQLiteConnectionOptions, SQLiteSession, SQLiteTransaction
from trader.infra.sqlite_policy import SQLiteIoPolicy
from trader.infra.sqlite_publication import SQLiteFileStamp


class PriceAuditInterruptedError(RuntimeError):
    """Only this audit's deadline or cancellation interrupted a bounded operation."""


@dataclass
class PriceAuditBudget:
    seconds: float
    cancelled: Callable[[], bool] = lambda: False
    clock: Callable[[], float] = time.monotonic
    phase: str = "metadata"
    interrupted: str | None = None
    deadline: float = field(init=False)

    def __post_init__(self) -> None:
        if not math.isfinite(self.seconds) or not 0 < self.seconds <= 7200:
            raise ValueError("price_audit_budget_invalid")
        self.deadline = self.clock() + self.seconds

    def check(self) -> None:
        if self.cancelled():
            self.interrupted = "cancelled"
        elif self.clock() >= self.deadline:
            self.interrupted = "budget_exhausted"
        if self.interrupted is not None:
            raise PriceAuditInterruptedError(self.interrupted)

    def progress(self) -> int:
        try:
            self.check()
        except PriceAuditInterruptedError:
            return 1
        return 0

    @contextmanager
    def connection(self, path: Path, policy: SQLiteIoPolicy) -> Iterator[SQLiteConnection]:
        self.check()
        RequirePriceAuditFile(path)
        timeout = min(policy.connection_timeout_seconds, max(0.001, self.deadline - self.clock()))
        wal = Path(str(path) + "-wal")
        if wal.is_symlink() or wal.exists() and not wal.is_file():
            raise ValueError("price_audit_source_path_unsafe")
        immutable = not wal.exists() or wal.stat().st_size == 0
        try:
            with SQLiteSession(
                path.resolve(), SQLiteConnectionOptions(read_only=True, immutable=immutable),
                sqlite_policy=replace(policy, connection_timeout_seconds=timeout),
            ) as connection:
                connection.observe_progress(self.progress, 10_000)
                with SQLiteTransaction(connection):
                    yield connection
                    self.check()
        except sqlite3.OperationalError as exc:
            if self.interrupted is not None and "interrupt" in str(exc).lower():
                raise PriceAuditInterruptedError(self.interrupted) from exc
            raise


def RequirePriceAuditFile(path: Path) -> None:
    if path.is_symlink() or not path.is_file() or any(parent.is_symlink() for parent in path.parents):
        raise ValueError("price_audit_source_missing_or_unsafe")


@dataclass(frozen=True)
class PriceAuditSource:
    path: str
    database: SQLiteFileStamp
    wal: SQLiteFileStamp | None


def _source_stamp(path: Path, *, optional: bool = False) -> SQLiteFileStamp | None:
    try:
        value = path.lstat()
    except FileNotFoundError:
        if optional:
            return None
        raise ValueError("price_audit_source_missing_or_unsafe") from None
    if not stat.S_ISREG(value.st_mode):
        raise ValueError("price_audit_source_missing_or_unsafe")
    return SQLiteFileStamp(value.st_dev, value.st_ino, value.st_size, value.st_mtime_ns, value.st_ctime_ns)


def CapturePriceAuditSources(paths: tuple[Path, ...], budget: PriceAuditBudget) -> tuple[PriceAuditSource, ...]:
    """Capture DB/WAL identities before metadata SQL; empty WAL remains distinct from absence."""
    sources: list[PriceAuditSource] = []
    for path in paths:
        budget.check()
        RequirePriceAuditFile(path)
        database = _source_stamp(path)
        if database is None:
            raise ValueError("price_audit_source_missing_or_unsafe")
        sources.append(PriceAuditSource(str(path.resolve()), database, _source_stamp(Path(str(path) + "-wal"), optional=True)))
    return tuple(sources)


def CheckPriceAuditSources(sources: tuple[PriceAuditSource, ...], budget: PriceAuditBudget) -> None:
    for source in sources:
        budget.check()
        if _source_stamp(Path(source.path), optional=True) != source.database or _source_stamp(Path(source.path + "-wal"), optional=True) != source.wal:
            raise ValueError("price_audit_metadata_source_changed")


def PriceAuditSourcesUnchanged(sources: tuple[PriceAuditSource, ...]) -> bool:
    """Finish stat protection even when the SQL audit has exhausted its deadline."""
    try:
        return all(
            _source_stamp(Path(source.path), optional=True) == source.database
            and _source_stamp(Path(source.path + "-wal"), optional=True) == source.wal
            for source in sources
        )
    except (OSError, ValueError):
        return False
