"""Atomic market-wide news slot admission and same-day snapshot recovery."""

from __future__ import annotations

import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import date, datetime
from pathlib import Path

from trader.infra.sqlite_connection import (
    EnsureSQLiteSchema,
    SQLiteConnection,
    SQLiteConnectionOptions,
    SQLiteSchema,
    SQLiteSession,
    SQLiteTransaction,
)
from trader.recommendation.application.runtime.gpt_schedule import GptSlot, GptTask
from trader.recommendation.application.runtime.news import NewsDay, NewsUnavailable
from trader.recommendation.application.runtime.schedule import ShanghaiNow
from trader.recommendation.domain.evidence.hotspots import HotspotSnapshot, HotspotStock, HotspotTheme, HotspotView

_SCHEMA = SQLiteSchema((
    """CREATE TABLE news_slots(
        task TEXT PRIMARY KEY, day TEXT NOT NULL, kind TEXT NOT NULL, scheduled_at TEXT NOT NULL,
        outcome TEXT NOT NULL, updated_at TEXT, judgment TEXT, risk TEXT
    )""",
    "CREATE INDEX news_slots_day ON news_slots(day,scheduled_at)",
    """CREATE TABLE themes(
        task TEXT NOT NULL REFERENCES news_slots(task), position INTEGER NOT NULL,
        name TEXT NOT NULL, source TEXT NOT NULL, PRIMARY KEY(task,position)
    )""",
    """CREATE TABLE stocks(
        task TEXT NOT NULL, theme INTEGER NOT NULL, position INTEGER NOT NULL,
        code TEXT NOT NULL, name TEXT NOT NULL, source TEXT NOT NULL,
        PRIMARY KEY(task,code), FOREIGN KEY(task,theme) REFERENCES themes(task,position)
    )""",
))


def _read_snapshot(db: SQLiteConnection, task: str) -> HotspotSnapshot:
    row = db.run("SELECT updated_at,judgment,risk FROM news_slots WHERE task=?", (task,)).require_one()
    themes = tuple(
        HotspotTheme(name, url, tuple(
            HotspotStock(*stock) for stock in db.run(
                "SELECT code,name,source FROM stocks WHERE task=? AND theme=? ORDER BY position", (task, position),
            )
        ))
        for position, name, url in db.run(
            "SELECT position,name,source FROM themes WHERE task=? ORDER BY position", (task,)
        )
    )
    if not themes or len(themes) > 6 or sum(len(item.stocks) for item in themes) > 2:
        raise NewsUnavailable("invalid_snapshot")
    return HotspotSnapshot(ShanghaiNow(datetime.fromisoformat(row[0])), themes, row[1], row[2])


@dataclass(frozen=True, slots=True)
class SQLiteHotspotJournal:
    path: Path

    @contextmanager
    def _session(self, *, read_only: bool = False, initialize: bool = False) -> Iterator[SQLiteConnection]:
        options = SQLiteConnectionOptions(read_only=read_only, foreign_keys=True, timeout_seconds=5.0)
        try:
            with SQLiteSession(self.path, options) as db, SQLiteTransaction(db, immediate=not read_only):
                EnsureSQLiteSchema(db, _SCHEMA, allow_create=initialize, exact=True)
                yield db
        except (sqlite3.Error, OSError, TypeError, ValueError) as exc:
            raise NewsUnavailable("news_journal_unavailable") from exc

    def read(self, day: date) -> NewsDay:
        empty = NewsDay(frozenset(), HotspotView("unavailable", None, "no_news_today"))
        if not self.path.is_file():
            return empty
        with self._session(read_only=True) as db:
            records = db.run(
                "SELECT task,outcome FROM news_slots WHERE day=? ORDER BY scheduled_at DESC,rowid DESC",
                (day.isoformat(),),
            ).fetchall()
            if not records:
                return empty
            attempted = frozenset(row[0] for row in records)
            success = next((task for task, outcome in records if outcome == "completed"), None)
            reason = records[0][1]
            if success is None:
                return NewsDay(attempted, HotspotView("unavailable", None, reason))
            snapshot = _read_snapshot(db, success)
            if snapshot.updated_at.date() != day:
                raise NewsUnavailable("snapshot_day_mismatch")
            if reason == "completed":
                return NewsDay(attempted, HotspotView("current", snapshot))
            return NewsDay(attempted, HotspotView("stale", snapshot, reason))

    def claim(self, slot: GptSlot, event_limit: int) -> bool:
        day = slot.scheduled_at.date().isoformat()
        if slot.task not in (GptTask.NEWS, GptTask.EVENT) or not 0 <= event_limit <= 8:
            raise NewsUnavailable("invalid_news_slot")
        with self._session(initialize=True) as db:
            if slot.task == GptTask.EVENT:
                # Failed and interrupted searches keep their place. Never retry an
                # orphaned search before independently reconciling the A1 ledger.
                count = db.run(
                    "SELECT COUNT(*) FROM news_slots WHERE day=? AND kind=?", (day, GptTask.EVENT.value)
                ).require_one()[0]
                if count >= event_limit:
                    return False
            result = db.run(
                """INSERT INTO news_slots(task,day,kind,scheduled_at,outcome)
                   VALUES(?,?,?,?,'pending') ON CONFLICT(task) DO NOTHING""",
                (slot.task_id, day, slot.task.value, slot.scheduled_at.isoformat()),
            )
            return result.rowcount == 1

    def finish(self, slot: GptSlot, snapshot: HotspotSnapshot | None, failure: str) -> None:
        if snapshot is not None and not slot.scheduled_at <= snapshot.updated_at < slot.deadline_at:
            raise NewsUnavailable("snapshot_outside_slot")
        with self._session() as db:
            updated = db.run(
                """UPDATE news_slots SET outcome=?,updated_at=?,judgment=?,risk=?
                   WHERE task=? AND outcome='pending'""",
                ("completed" if snapshot else failure, snapshot.updated_at.isoformat() if snapshot else None,
                 snapshot.judgment if snapshot else None, snapshot.risk if snapshot else None, slot.task_id),
            )
            if updated.rowcount != 1:
                raise NewsUnavailable("slot_not_pending")
            if snapshot is None:
                return
            for position, theme in enumerate(snapshot.themes):
                db.run("INSERT INTO themes VALUES(?,?,?,?)", (slot.task_id, position, theme.name, theme.source_url))
                db.run_many("INSERT INTO stocks VALUES(?,?,?,?,?,?)", (
                    (slot.task_id, position, index, stock.code, stock.name, stock.source_url)
                    for index, stock in enumerate(theme.stocks)
                ))


__all__ = ["SQLiteHotspotJournal"]
