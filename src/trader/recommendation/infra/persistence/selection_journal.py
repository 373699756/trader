"""Daily selection slot claims and write-once originals, separate from formal freezes."""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import date, datetime
from pathlib import Path

from trader.infra.openai.contracts import OpenAIModel
from trader.infra.serialization.canonical_codec import CanonicalDigest, CanonicalText
from trader.infra.serialization.fields import AsSequence, IsFiniteNumber, IsInteger, IsSha256Text, IsTextSequence
from trader.infra.sqlite_connection import (
    EnsureSQLiteSchema,
    SQLiteConnection,
    SQLiteConnectionOptions,
    SQLiteSchema,
    SQLiteSession,
    SQLiteTransaction,
)
from trader.recommendation.application.runtime.gpt_schedule import GptSlot, GptTask
from trader.recommendation.application.runtime.market_selection import (
    FinalSelection,
    MarketCoverage,
    MarketScan,
    ScanBatch,
    SelectionChoice,
    SelectionReply,
)
from trader.recommendation.application.runtime.schedule import ShanghaiNow
from trader.recommendation.application.runtime.selection_originals import (
    SelectionDay,
    SelectionUnavailable,
    VerifyClose,
    VerifyOriginal,
)
from trader.recommendation.domain.market.models import Board
from trader.recommendation.domain.publication.models import Strategy
from trader.recommendation.domain.selection.financials import SelectionFinancials
from trader.recommendation.domain.selection.gpt_market import SelectionStock
from trader.recommendation.domain.selection.originals import OriginalSeat, SeatQuote, SelectionClose, SelectionOriginal

_SCHEMA = SQLiteSchema((
    """CREATE TABLE selection_slots(
        day TEXT NOT NULL, kind TEXT NOT NULL, task TEXT NOT NULL UNIQUE,
        scheduled TEXT NOT NULL, deadline TEXT NOT NULL, result TEXT, digest TEXT,
        PRIMARY KEY(day,kind), CHECK((result IS NULL) = (digest IS NULL))
    )""",
    """CREATE TABLE selection_originals(
        day TEXT NOT NULL, strategy TEXT NOT NULL, content TEXT NOT NULL, digest TEXT NOT NULL,
        PRIMARY KEY(day,strategy)
    )""",
    """CREATE TABLE selection_closes(
        day TEXT NOT NULL, strategy TEXT NOT NULL, content TEXT NOT NULL, digest TEXT NOT NULL,
        PRIMARY KEY(day,strategy),
        FOREIGN KEY(day,strategy) REFERENCES selection_originals(day,strategy)
    )""",
))
_TARGETS = {GptTask.FINAL_TOMORROW: Strategy.TOMORROW, GptTask.FINAL_D25: Strategy.D25}


def _object(raw: object) -> Mapping[str, object]:
    if not isinstance(raw, dict):
        raise ValueError("object_required")
    return raw


def _items(raw: object) -> tuple[Mapping[str, object], ...]:
    values = AsSequence(raw)
    if values is None:
        raise ValueError("list_required")
    return tuple(_object(item) for item in values)


def _text(raw: object) -> str:
    if not isinstance(raw, str):
        raise ValueError("text_required")
    return raw


def _texts(raw: object) -> tuple[str, ...]:
    if not IsTextSequence(raw):
        raise ValueError("texts_required")
    return tuple(raw)


def _pairs(raw: object) -> tuple[tuple[str, str], ...]:
    values = AsSequence(raw)
    if values is None:
        raise ValueError("pairs_required")
    return tuple((code, reason) for code, reason in (_texts(item) for item in values))


def _integer(raw: object) -> int:
    if not IsInteger(raw):
        raise ValueError("integer_required")
    return raw


def _number(raw: object) -> float:
    if not IsFiniteNumber(raw):
        raise ValueError("number_required")
    return raw


def _optional(raw: object) -> float | None:
    return None if raw is None else _number(raw)


def _time(raw: object) -> datetime:
    return ShanghaiNow(datetime.fromisoformat(_text(raw)))


def _boolean(raw: object) -> bool:
    if not isinstance(raw, bool):
        raise ValueError("boolean_required")
    return raw


def _financials(raw: object) -> SelectionFinancials | None:
    if raw is None:
        return None
    item = _object(raw)
    source = _text(item["source"])
    if source != "supplier" and source != "supplemented":
        raise ValueError("invalid_financial_source")
    return SelectionFinancials(
        _text(item["code"]), date.fromisoformat(_text(item["report_date"])), _time(item["available_at"]),
        "supplier" if source == "supplier" else "supplemented", _texts(item["supplemented"]),
        _optional(item["basic_eps"]), _optional(item["book_value_per_share"]),
        _optional(item["revenue_growth_pct"]), _optional(item["net_profit_growth_pct"]),
        _optional(item["core_profit_growth_pct"]), _optional(item["roe_pct"]),
        _optional(item["parent_net_profit"]), _optional(item["core_net_profit"]),
    )


def _stock(item: Mapping[str, object]) -> SelectionStock:
    return SelectionStock(
        _text(item["code"]), _text(item["name"]), Board(item["board"]), _text(item["industry"]),
        _boolean(item["unverified_st"]),
        _text(item["source"]), _time(item["source_time"]), _time(item["received_time"]), _number(item["price"]),
        _number(item["pct_change"]), _number(item["amount"]), _optional(item["turnover_rate"]),
        _optional(item["volume_ratio"]), _optional(item["market_cap"]), _optional(item["report_loss"]),
        _optional(item["financial_deterioration"]), _texts(item["risk_flags"]), _texts(item["news_sources"]),
        _optional(item["return_5d"]), _optional(item["return_20d"]), _optional(item["volatility_20d"]),
        _optional(item["max_drawdown_20d"]), _optional(item["amount_median_20d"]),
        _optional(item["industry_strength"]), _optional(item["change_5m"]), _financials(item["financials"]),
    )


def _reply(raw: object) -> SelectionReply:
    item = _object(raw)
    return SelectionReply(
        tuple(SelectionChoice(
            Strategy(choice["strategy"]), _text(choice["code"]), _integer(choice["rank"]),
            _text(choice["reason"]), _text(choice["risk"]), _text(choice["source"]),
        ) for choice in _items(item["choices"])),
        _integer(item["attempts"]), _text(item["error"]), _text(item["model"]),
    )


def _result(kind: GptTask, record: Mapping[str, object]) -> MarketScan | FinalSelection:
    completed = _time(record["completed_at"]) if record["completed_at"] is not None else None
    if kind is not GptTask.MARKET_SCAN:
        return FinalSelection(
            Strategy(record["strategy"]), _text(record["task_id"]), _text(record["input_digest"]),
            _text(record["news_status"]), _reply(record["reply"]),
            tuple(_stock(stock) for stock in _items(record["stocks"])), completed, _text(record["scan_digest"]),
        )
    coverage = None
    if record["market"] is not None:
        item = _object(record["market"])
        coverage = MarketCoverage(
            _time(item["as_of"]), _text(item["reference"]), _integer(item["total"]), _texts(item["eligible"]),
            _pairs(item["excluded"]), _pairs(item["gaps"]), _text(item["news_status"]), _text(item["digest"]),
            _integer(item["market_batch_size"]), _integer(item["top_k"]),
        )
    batches = tuple(ScanBatch(
        _text(batch["task_id"]), _texts(batch["codes"]), _text(batch["input_digest"]), _reply(batch["reply"]),
    ) for batch in _items(record["batches"]))
    return MarketScan(coverage, batches, _text(record["error"]), completed)


def _seat_quotes(raw: object) -> tuple[SeatQuote, ...]:
    return tuple(SeatQuote(
        _integer(item["rank"]), _text(item["code"]), _number(item["price"]), _time(item["source_time"]),
        _time(item["received_time"]), _text(item["quote_source"]), _boolean(item["at_upper_limit"]),
    ) for item in _items(raw))


def _original(record: Mapping[str, object]) -> SelectionOriginal:
    return SelectionOriginal(
        Strategy(record["strategy"]), _time(record["published_at"]), _text(record["scan_model"]),
        _text(record["final_model"]), _text(record["news_status"]), _integer(record["total"]),
        _integer(record["eligible"]), _integer(record["covered"]), _integer(record["batch_count"]),
        _text(record["market_digest"]), _text(record["final_input_digest"]), _text(record["scan_digest"]),
        _text(record["final_digest"]),
        tuple(OriginalSeat(
            _integer(item["rank"]), _text(item["code"]), _text(item["name"]), Board(item["board"]),
            _text(item["reason"]), _text(item["risk"]), _text(item["source"]), _number(item["price"]),
            _time(item["source_time"]), _time(item["received_time"]), _text(item["quote_source"]),
            _text(item["evidence_digest"]), _boolean(item["unverified_st"]),
        ) for item in _items(record["seats"])),
        _seat_quotes(record["excluded_at_limit"]),
    )


def _close(record: Mapping[str, object]) -> SelectionClose:
    return SelectionClose(
        Strategy(record["strategy"]), _text(record["original_digest"]), _time(record["frozen_at"]),
        _time(record["observed_at"]), _seat_quotes(record["seats"]),
    )


def _check_slot(slot: GptSlot) -> None:
    if (
        slot.task not in (GptTask.MARKET_SCAN, *_TARGETS)
        or slot.scheduled_at.date() != slot.deadline_at.date() or slot.scheduled_at >= slot.deadline_at
    ):
        raise SelectionUnavailable("invalid_selection_slot")


def _check_result(slot: GptSlot, result: MarketScan | FinalSelection) -> None:
    if isinstance(result, MarketScan):
        if slot.task is not GptTask.MARKET_SCAN or not result.error and (
            not result.complete or result.market is None or result.completed_at is None
            or not slot.scheduled_at <= result.market.as_of <= result.completed_at < slot.deadline_at
            or not IsSha256Text(result.market.digest) or not result.market.reference
            or any(
                batch.task_id != f"{slot.task_id}.{index:03d}" or not IsSha256Text(batch.input_digest)
                or batch.reply.model != OpenAIModel.SOL.value or batch.reply.attempts != 1
                for index, batch in enumerate(result.batches, 1)
            )
        ):
            raise SelectionUnavailable("invalid_scan")
    elif result.task_id != slot.task_id or result.strategy is not _TARGETS.get(slot.task) or not result.reply.error and (
        result.completed_at is None or not slot.scheduled_at <= result.completed_at < slot.deadline_at
        or not IsSha256Text(result.input_digest) or not IsSha256Text(result.scan_digest)
        or result.reply.model != OpenAIModel.ASTRA.value or result.reply.attempts != 1
    ):
        raise SelectionUnavailable("invalid_final")


def _read(db: SQLiteConnection, day: date) -> SelectionDay:
    scan = None
    attempted: set[str] = set()
    finals: list[FinalSelection] = []
    for kind, task, start, deadline, body, digest in db.run(
        "SELECT kind,task,scheduled,deadline,result,digest FROM selection_slots WHERE day=? ORDER BY kind",
        (day.isoformat(),),
    ):
        slot = GptSlot(GptTask(kind), _time(start), _time(deadline))
        _check_slot(slot)
        if task != slot.task_id or slot.scheduled_at.date() != day:
            raise SelectionUnavailable("selection_slot_mismatch")
        attempted.add(task)
        if body is None:
            continue
        result = _result(slot.task, _object(json.loads(body)))
        if body != CanonicalText(result) or digest != CanonicalDigest(result):
            raise SelectionUnavailable("selection_result_mismatch")
        _check_result(slot, result)
        if isinstance(result, MarketScan):
            scan = result
        else:
            finals.append(result)
    originals: list[SelectionOriginal] = []
    invalid: set[Strategy] = set()
    for strategy, content, digest in db.run(
        "SELECT strategy,content,digest FROM selection_originals WHERE day=? ORDER BY strategy DESC", (day.isoformat(),)
    ):
        target = Strategy(strategy)
        try:
            original = _original(_object(json.loads(content)))
            final = next((item for item in finals if item.strategy is target), None)
            if (
                original.strategy is not target or original.published_at.date() != day
                or digest != original.digest or content != CanonicalText(original) or scan is None or final is None
                or not VerifyOriginal(original, scan, final)
            ):
                invalid.add(target)
            else:
                originals.append(original)
        except (TypeError, ValueError, KeyError, RecursionError, OverflowError):
            invalid.add(target)
    closes: list[SelectionClose] = []
    invalid_closes: set[Strategy] = set()
    for strategy, content, digest in db.run(
        "SELECT strategy,content,digest FROM selection_closes WHERE day=? ORDER BY strategy DESC", (day.isoformat(),)
    ):
        target = Strategy(strategy)
        try:
            close = _close(_object(json.loads(content)))
            locked = next((item for item in originals if item.strategy is target), None)
            if (
                locked is None or digest != CanonicalDigest(close) or content != CanonicalText(close)
                or not VerifyClose(close, locked)
            ):
                invalid_closes.add(target)
            else:
                closes.append(close)
        except (TypeError, ValueError, KeyError, RecursionError, OverflowError):
            invalid_closes.add(target)
    return SelectionDay(
        frozenset(attempted), scan, tuple(finals), tuple(originals), frozenset(invalid),
        tuple(closes), frozenset(invalid_closes),
    )


@dataclass(frozen=True, slots=True)
class SQLiteSelectionJournal:
    path: Path

    @contextmanager
    def _session(self, *, read_only: bool = False, initialize: bool = False) -> Iterator[SQLiteConnection]:
        if not initialize and not self.path.is_file():
            raise SelectionUnavailable("selection_journal_missing")
        options = SQLiteConnectionOptions(read_only=read_only, foreign_keys=True, timeout_seconds=5.0)
        try:
            with SQLiteSession(self.path, options) as db, SQLiteTransaction(db, immediate=not read_only):
                EnsureSQLiteSchema(db, _SCHEMA, allow_create=initialize, exact=True)
                yield db
        except (sqlite3.Error, OSError, TypeError, ValueError, KeyError, RecursionError, OverflowError) as exc:
            raise SelectionUnavailable("selection_journal_unavailable") from exc

    def read(self, day: date) -> SelectionDay:
        if not self.path.exists():
            return SelectionDay()
        with self._session(read_only=True) as db:
            return _read(db, day)

    def claim(self, slot: GptSlot) -> bool:
        _check_slot(slot)
        with self._session(initialize=True) as db:
            return db.run(
                """INSERT INTO selection_slots(day,kind,task,scheduled,deadline) VALUES(?,?,?,?,?)
                   ON CONFLICT(day,kind) DO NOTHING""",
                (slot.scheduled_at.date().isoformat(), slot.task.value, slot.task_id,
                 slot.scheduled_at.isoformat(), slot.deadline_at.isoformat()),
            ).rowcount == 1

    def finish(self, slot: GptSlot, result: MarketScan | FinalSelection) -> None:
        _check_slot(slot)
        _check_result(slot, result)
        content, digest = CanonicalText(result), CanonicalDigest(result)
        with self._session() as db:
            if db.run(
                """UPDATE selection_slots SET result=?,digest=?
                   WHERE task=? AND scheduled=? AND deadline=? AND result IS NULL""",
                (content, digest, slot.task_id, slot.scheduled_at.isoformat(), slot.deadline_at.isoformat()),
            ).rowcount != 1:
                raise SelectionUnavailable("selection_slot_not_pending")

    def save(self, original: SelectionOriginal) -> bool:
        day = original.published_at.date()
        with self._session() as db:
            snapshot = _read(db, day)
            final = snapshot.final(original.strategy)
            if snapshot.scan is None or final is None or not VerifyOriginal(original, snapshot.scan, final):
                raise SelectionUnavailable("selection_evidence_mismatch")
            return db.run(
                """INSERT INTO selection_originals(day,strategy,content,digest) VALUES(?,?,?,?)
                   ON CONFLICT(day,strategy) DO NOTHING""",
                (day.isoformat(), original.strategy.value, CanonicalText(original), original.digest),
            ).rowcount == 1

    def save_close(self, close: SelectionClose) -> bool:
        day = close.frozen_at.date()
        with self._session() as db:
            snapshot = _read(db, day)
            locked = next((item for item in snapshot.originals if item.strategy is close.strategy), None)
            if locked is None or not VerifyClose(close, locked):
                raise SelectionUnavailable("selection_close_mismatch")
            return db.run(
                """INSERT INTO selection_closes(day,strategy,content,digest) VALUES(?,?,?,?)
                   ON CONFLICT(day,strategy) DO NOTHING""",
                (day.isoformat(), close.strategy.value, CanonicalText(close), CanonicalDigest(close)),
            ).rowcount == 1
