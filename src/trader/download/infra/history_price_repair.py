"""Durable whole-stock replacement journal; replay completes before snapshot publication."""

from __future__ import annotations

from datetime import date
from pathlib import Path
from typing import TYPE_CHECKING, cast

from trader.download.application.history_ports import HistoryRepairTiming
from trader.download.domain.history_price_qualification import QualifyHistoryPairs, QualifyReplacementWindow
from trader.download.domain.history_revision import HistoryRevision
from trader.download.domain.published_history import ProjectHistoryCell, PublishedHistoryWindow
from trader.download.domain.security_master import ListedSecurity, ListingBoard
from trader.infra.sqlite_policy import SQLiteIoPolicy

if TYPE_CHECKING:
    from trader.download.infra.history_direct_prices import HistoryDirectPrices
from trader.download.infra.history_inferred_review import RecordHistoryInferredSuspensions
from trader.download.infra.price_repair_attempts import (
    PriceRepairAttempts,
    RecordTencentCheck,
    RepairSource,
    TencentRecheckDue,
)
from trader.download.infra.published_history_codec import DecodePublishedHistoryCellPayload, EncodePublishedHistoryCell
from trader.infra.sqlite_codec import DecodeDate, EncodeDate
from trader.infra.sqlite_connection import SQLiteConnectionOptions, SQLiteSession, SQLiteTransaction


class HistoryPriceRepair:
    def __init__(self, root: Path, *, sqlite_policy: SQLiteIoPolicy) -> None:
        self._sqlite_policy = sqlite_policy
        self._path = root / "catalog.sqlite3"

    def source(self, code: str, sequence: int) -> RepairSource:
        return self._recorded_source(code, sequence) or "tencent"

    def _recorded_source(self, code: str, sequence: int) -> RepairSource | None:
        with SQLiteSession(self._path, SQLiteConnectionOptions(read_only=True), sqlite_policy=self._sqlite_policy) as connection:
            row = connection.run(
                "SELECT source FROM price_source WHERE code=? AND sync_sequence<=? ORDER BY sync_sequence DESC LIMIT 1",
                (code, sequence),
            ).fetchone()
        return cast(RepairSource, row[0]) if row else None

    def source_codes(self, source: RepairSource, *, through_sequence: int | None = None) -> frozenset[str]:
        """A published reader must ignore source changes from a later download."""
        with SQLiteSession(self._path, SQLiteConnectionOptions(read_only=True), sqlite_policy=self._sqlite_policy) as connection:
            rows = connection.run(
                "SELECT p.code FROM price_source p WHERE p.source=? AND p.sync_sequence=("
                "SELECT MAX(s.sync_sequence) FROM price_source s WHERE s.code=p.code "
                "AND (? IS NULL OR s.sync_sequence<=?))",
                (source, through_sequence, through_sequence),
            )
            return frozenset(row[0] for row in rows)

    def recheck_due(self, codes: frozenset[str], calendar: tuple[date, ...]) -> frozenset[str]:
        with SQLiteSession(self._path, SQLiteConnectionOptions(read_only=True), sqlite_policy=self._sqlite_policy) as connection:
            return frozenset(code for code in codes if TencentRecheckDue(connection, code, calendar))

    def record_tencent_check(self, code: str, day: date) -> None:
        with SQLiteSession(self._path, sqlite_policy=self._sqlite_policy) as connection, SQLiteTransaction(connection, immediate=True):
            RecordTencentCheck(connection, code, day)

    def reserve(self, code: str, dates: tuple[date, ...], batch: str) -> tuple[date, ...]:
        with SQLiteSession(self._path, sqlite_policy=self._sqlite_policy) as connection, SQLiteTransaction(connection, immediate=True):
            return PriceRepairAttempts(connection).reserve(code, dates, batch)

    def fail(self, code: str, batch: str, reason: str) -> None:
        with SQLiteSession(self._path, sqlite_policy=self._sqlite_policy) as connection, SQLiteTransaction(connection, immediate=True):
            PriceRepairAttempts(connection).fail(code, batch, reason)

    def replace(
        self, security: ListedSecurity, dates: tuple[date, ...], incoming: PublishedHistoryWindow,
        prices: HistoryDirectPrices, sequence: int, *, source: RepairSource = "baostock",
        timing: HistoryRepairTiming | None = None,
    ) -> None:
        started = timing.monotonic() if timing else 0.0
        cells = prices.read(security.code, dates, timing=timing)
        previous = PublishedHistoryWindow(security.code, tuple(ProjectHistoryCell(c) for c in cells))
        if timing:
            timing.recheck_read_seconds += timing.monotonic() - started
            started = timing.monotonic()
        try:
            candidate = QualifyReplacementWindow(
                dates, previous, incoming,
                same_tencent=source == "tencent" and self._recorded_source(security.code, sequence) == "tencent",
            )
        finally:
            if timing:
                timing.qualification_seconds += timing.monotonic() - started
        started = timing.monotonic() if timing else 0.0
        with SQLiteSession(self._path, sqlite_policy=self._sqlite_policy) as connection, SQLiteTransaction(connection, immediate=True):
            self._require_unpublished(connection.run(
                "SELECT MAX(sync_sequence) FROM published_snapshot"
            ).require_one()[0], sequence)
            connection.run_many(
                "INSERT INTO price_replacement VALUES(?,?,?,?,?,?)",
                ((security.code, EncodeDate(c.trade_date), sequence, security.board, source, EncodePublishedHistoryCell(c))
                 for c in candidate.cells),
            )
        self.replay(sequence, prices, codes=frozenset({security.code}))
        if timing:
            timing.persistence_seconds += timing.monotonic() - started

    @staticmethod
    def _require_unpublished(published: int | None, sequence: int) -> None:
        if published is not None and published >= sequence:
            raise RuntimeError("history_replacement_already_published")

    def replay(self, sequence: int, prices: HistoryDirectPrices, *, codes: frozenset[str]) -> None:
        # The complete validated candidate is durable before touching annual files.
        # A crash may leave some annual writes; replay needs no second supplier call.
        with SQLiteSession(self._path, SQLiteConnectionOptions(read_only=True), sqlite_policy=self._sqlite_policy) as connection:
            self._require_unpublished(connection.run("SELECT MAX(sync_sequence) FROM published_snapshot").require_one()[0], sequence)
            selected = tuple(
                row[0] for row in connection.run("SELECT DISTINCT code FROM price_replacement ORDER BY code")
                if row[0] in codes
            )
        for code in selected:
            with SQLiteSession(self._path, SQLiteConnectionOptions(read_only=True), sqlite_policy=self._sqlite_policy) as connection:
                rows = connection.run(
                    "SELECT trade_date,sync_sequence,board,source,payload FROM price_replacement WHERE code=? ORDER BY trade_date", (code,)
                ).fetchall()
            if any(row[1] != sequence for row in rows):
                raise RuntimeError("history_replacement_sequence_conflict")
            dates = tuple(DecodeDate(row[0]) for row in rows)
            window = PublishedHistoryWindow(code, tuple(DecodePublishedHistoryCellPayload(code, day.isoformat(), row[4]) for day, row in zip(dates, rows, strict=True)))
            inferred = tuple(cell.trade_date for cell in window.cells if cell.status == "tencent_inferred_suspended")
            prior = PublishedHistoryWindow(code, ())
            same_tencent = bool(inferred) and rows[0][3] == "tencent" and self._recorded_source(code, sequence) == "tencent"
            if same_tencent:
                prior = PublishedHistoryWindow(code, tuple(ProjectHistoryCell(c) for c in prices.read(code, inferred)))
            if QualifyReplacementWindow(dates, prior, window, same_tencent=same_tencent) != window:
                raise RuntimeError("history_replacement_source_conflict")
            if any(row[2:4] != rows[0][2:4] for row in rows) or rows[0][3] not in ("tencent", "baostock"):
                raise RuntimeError("history_replacement_source_conflict")
            cells = QualifyHistoryPairs(code, dates, window)
            board = cast(ListingBoard, rows[0][2])
            source = cast(RepairSource, rows[0][3])
            for year in sorted({day.year for day in dates}):
                partition = prices.writable_month(year, 1)
                partition.replace_unpublished_code(
                    tuple(HistoryRevision(sequence, board, cell, None, None, None) for cell in cells if cell.trade_date.year == year), sequence
                )
            with SQLiteSession(self._path, sqlite_policy=self._sqlite_policy) as connection, SQLiteTransaction(connection, immediate=True):
                connection.run("INSERT OR REPLACE INTO price_source VALUES(?,?,?)", (code, sequence, source))
                RecordHistoryInferredSuspensions(connection, code, dates, inferred, sequence, dates[-1], reviewed_dates=inferred)
                RecordTencentCheck(connection, code, dates[-1], initial=source == "baostock")
                for table in ("download_gaps", "download_qfq_unusable"):
                    connection.run_many(f"DELETE FROM {table} WHERE code=? AND trade_date=?", ((code, EncodeDate(day)) for day in dates))
                PriceRepairAttempts(connection).resolve(code, dates, source)
                connection.run("UPDATE download_tasks SET tencent_done=1,failure=NULL WHERE code=?", (code,))
                connection.run("DELETE FROM price_replacement WHERE code=?", (code,))
