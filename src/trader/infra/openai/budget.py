"""Serialize admission across processes without holding a transaction during HTTP."""

from __future__ import annotations

import hashlib
import json
import sqlite3
from bisect import bisect_left, bisect_right
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from trader.infra.clock.shanghai import InShanghaiTime
from trader.infra.openai.contracts import OpenAIGrant, OpenAIModel, OpenAIRequest, OpenAIUsage
from trader.infra.sqlite_connection import (
    EnsureSQLiteSchema,
    SQLiteConnection,
    SQLiteConnectionOptions,
    SQLiteSchema,
    SQLiteSession,
    SQLiteTransaction,
)

_SCHEMA = SQLiteSchema((
    """CREATE TABLE periods(
        starts REAL PRIMARY KEY, expires REAL NOT NULL, authorization TEXT NOT NULL
    )""",
    """CREATE TABLE attempts(
        id INTEGER PRIMARY KEY, starts REAL NOT NULL REFERENCES periods(starts),
        created REAL NOT NULL, task TEXT NOT NULL, attempt INTEGER NOT NULL CHECK(attempt BETWEEN 1 AND 3),
        manual_run TEXT NOT NULL, model TEXT NOT NULL, reserved INTEGER NOT NULL CHECK(reserved > 0),
        outcome TEXT NOT NULL, cost INTEGER CHECK(cost >= 0), input_tokens INTEGER, output_tokens INTEGER,
        cached_tokens INTEGER, cache_write_tokens INTEGER, search_calls INTEGER, UNIQUE(task,attempt)
    )""",
))
_MANUAL_LIMIT_NUSD = 2_000_000_000
_MANUAL_SESSION_NUSD = 100_000_000
_SCAN_BATCH_NUSD = 72_000_000
_REVIEW_AND_FINALS_NUSD = 1_310_000_000


class BudgetError(Exception):
    """Errors carry fixed, non-sensitive failure codes."""


@dataclass(frozen=True, slots=True)
class Reservation:
    identity: int
    task_digest: str
    attempt: int
    model: OpenAIModel
    amount_nusd: int


@dataclass(frozen=True, slots=True)
class TradingAllowance:
    remaining_nusd: int
    sessions: int
    daily_nusd: int
    today_spent_nusd: int
    manual_remaining_nusd: int


def _digest(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


def _authorization(grant: OpenAIGrant) -> str:
    return _digest(json.dumps((
        grant.organization, grant.project, grant.allowance_nusd, grant.protected_nusd,
        grant.request_limit, grant.requests_per_minute, sorted(item.value for item in grant.models),
        sorted(grant.search_domains), grant.verified_search_input_limit, grant.verified_search_call_limit,
        tuple(day.isoformat() for day in grant.trading_days),
    )))


def _verify_period(db: SQLiteConnection, grant: OpenAIGrant, *, initialize: bool = False) -> None:
    expected = (grant.starts_at.timestamp(), grant.expires_at.timestamp(), _authorization(grant))
    current = db.run("SELECT starts,expires,authorization FROM periods ORDER BY starts DESC LIMIT 1").fetchall()
    if initialize and not current:
        db.run("INSERT INTO periods VALUES(?,?,?)", expected)
    elif len(current) != 1 or tuple(current[0]) != expected:
        raise BudgetError("period_unverified")


def _upper_cost(request: OpenAIRequest, input_limit: int) -> int:
    # No discounts presumed. Include every allowed tool call and its possible input.
    return OpenAIUsage(input_limit, request.max_output_tokens, 0, input_limit, request.max_search_calls).cost_nusd(request.model)


def _allowance(db: SQLiteConnection, grant: OpenAIGrant, now: datetime) -> TradingAllowance:
    spent, today, manual = db.run(
        """SELECT COALESCE(SUM(COALESCE(cost,reserved)),0),
                  COALESCE(SUM(COALESCE(cost,reserved)) FILTER(WHERE created>=?),0),
                  COALESCE(SUM(COALESCE(cost,reserved)) FILTER(WHERE manual_run!=''),0)
           FROM attempts WHERE starts=?""",
        (now.replace(hour=0, minute=0, second=0, microsecond=0).timestamp(), grant.starts_at.timestamp()),
    ).require_one()
    days = grant.trading_days
    sessions = len(days) - bisect_left(days, now.date())
    available = grant.allowance_nusd - spent - grant.protected_nusd
    daily = max(0, available + today) // sessions if sessions else 0
    accrued = bisect_right(days, now.date()) * _MANUAL_SESSION_NUSD
    return TradingAllowance(max(0, available), sessions, daily, today, max(0, min(accrued - manual, available)))


def _require_capacity(
    db: SQLiteConnection, grant: OpenAIGrant, now: datetime, *, amount: int, requests: int, run: str, protected: bool,
) -> None:
    # Unknown fees count in full for the entire verified period.
    spent, count, recent, manual, blocked = db.run(
        """SELECT COALESCE(SUM(COALESCE(cost,reserved)),0),
                  COUNT(*) FILTER(WHERE outcome!='unsent'),
                  (SELECT COUNT(*) FROM attempts WHERE created>? AND outcome!='unsent'),
                  COALESCE(SUM(COALESCE(cost,reserved)) FILTER(WHERE manual_run=?),0),
                  COUNT(*) FILTER(WHERE cost>reserved OR outcome IN (
                      'quota','account_mismatch','invalid_receipt','model_mismatch','usage_exceeded'
                  ))
           FROM attempts WHERE starts=?""",
        (now.timestamp() - 60, run, grant.starts_at.timestamp()),
    ).require_one()
    if blocked:
        raise BudgetError("reconciliation_required")
    if count + requests > grant.request_limit:
        raise BudgetError("request_limit")
    if recent + requests > grant.requests_per_minute:
        raise BudgetError("rate_limit")
    floor = 0 if protected else grant.protected_nusd
    if spent + amount + floor > grant.allowance_nusd:
        raise BudgetError("budget_exhausted")
    if run and (manual + amount > _MANUAL_LIMIT_NUSD or (
        grant.trading_days and amount > _allowance(db, grant, now).manual_remaining_nusd
    )):
        raise BudgetError("manual_limit")


@dataclass(frozen=True, slots=True)
class OpenAIBudget:
    path: Path
    clock: Callable[[], datetime]

    def matches(self, grant: OpenAIGrant) -> bool:
        """Read the local enrollment without creating a ledger or replacing an old grant."""
        try:
            with SQLiteSession(self.path, SQLiteConnectionOptions(read_only=True, timeout_seconds=1.0)) as db:
                _verify_period(db, grant)
                blocked = db.run(
                    """SELECT COUNT(*) FROM attempts WHERE starts=? AND (cost>reserved OR outcome IN (
                        'quota','account_mismatch','invalid_receipt','model_mismatch','usage_exceeded'
                    ))""", (grant.starts_at.timestamp(),),
                ).require_one()[0]
                return isinstance(blocked, int) and blocked == 0
        except (BudgetError, sqlite3.Error, OSError):
            return False

    @contextmanager
    def _write(self, *, initialize: bool = False, timeout_seconds: float = 5.0) -> Iterator[SQLiteConnection]:
        try:
            if not initialize and not self.path.is_file():
                raise BudgetError("ledger_unavailable")
            options = SQLiteConnectionOptions(timeout_seconds=min(timeout_seconds, 5.0), foreign_keys=True)
            with SQLiteSession(self.path, options) as db, SQLiteTransaction(db, immediate=True):
                EnsureSQLiteSchema(db, _SCHEMA, allow_create=initialize, exact=True)
                yield db
        except (sqlite3.Error, OSError) as exc:
            raise BudgetError("ledger_unavailable") from exc

    def initialize(self, grant: OpenAIGrant) -> None:
        """Explicit provisioning only. The request path never creates a new allowance."""
        if grant.price_verified is not True or grant.credit_only_verified is not True:
            raise BudgetError("authorization_required")
        with self._write(initialize=True) as db:
            _verify_period(db, grant, initialize=True)

    @contextmanager
    def authorize_period(
        self, grant: OpenAIGrant, *, previous_authorization: str, verified_balance_nusd: int,
    ) -> Iterator[None]:
        """Operator-only compare-and-set. Preserve every receipt, reservation and attempt ID."""
        now = InShanghaiTime(self.clock())
        if (
            not grant.price_verified or not grant.credit_only_verified or not grant.trading_days
            or not grant.starts_at <= now < grant.expires_at
            or type(verified_balance_nusd) is not int or verified_balance_nusd <= grant.protected_nusd
            or grant.allowance_nusd > 100_000_000_000 or grant.protected_nusd != 1_000_000_000
        ):
            raise BudgetError("authorization_required")
        with self._write() as db:
            starts, expires, prior = db.run(
                "SELECT starts,expires,authorization FROM periods ORDER BY starts DESC LIMIT 1"
            ).require_one()
            if prior != previous_authorization:
                raise BudgetError("period_unverified")
            settled, blocked = db.run(
                """SELECT COALESCE(SUM(cost),0), COUNT(*) FILTER(
                       WHERE cost>reserved OR outcome IN ('pending','quota','account_mismatch',
                                                         'invalid_receipt','model_mismatch','usage_exceeded'))
                   FROM attempts WHERE starts=?""", (starts,),
            ).require_one()
            if blocked:
                raise BudgetError("reconciliation_required")
            if starts == grant.starts_at.timestamp() and expires == grant.expires_at.timestamp():
                if grant.allowance_nusd != verified_balance_nusd + settled:
                    raise BudgetError("period_unverified")
                db.run("UPDATE periods SET authorization=? WHERE starts=?", (_authorization(grant), starts))
            elif grant.starts_at.timestamp() >= expires and grant.allowance_nusd == verified_balance_nusd:
                db.run(
                    "INSERT INTO periods VALUES(?,?,?)",
                    (grant.starts_at.timestamp(), grant.expires_at.timestamp(), _authorization(grant)),
                )
            else:
                raise BudgetError("period_unverified")
            yield

    def allowance(self, grant: OpenAIGrant) -> TradingAllowance:
        """Read today's rolling target and the independently accrued Company allowance."""
        now = InShanghaiTime(self.clock())
        if not grant.starts_at <= now < grant.expires_at:
            raise BudgetError("period_unverified")
        with SQLiteSession(self.path, SQLiteConnectionOptions(read_only=True, timeout_seconds=1.0)) as db:
            _verify_period(db, grant)
            return _allowance(db, grant, now)

    def require_coverage(
        self, requests: tuple[tuple[OpenAIRequest, int], ...], grant: OpenAIGrant, *, timeout_seconds: float,
    ) -> None:
        """Check the first physical attempt of each distinct automatic batch, without booking any credit."""
        if (
            not requests or len({_digest(request.task) for request, _ in requests}) != len(requests)
            or any(request.manual_run or request.use_protected for request, _ in requests)
        ):
            raise BudgetError("invalid_coverage_request")
        with self._write(timeout_seconds=timeout_seconds) as db:
            now = InShanghaiTime(self.clock())
            _verify_period(db, grant)
            for request, _ in requests:
                if not grant.permits(request, now):
                    raise BudgetError("authorization_required")
                if db.run("SELECT COUNT(*) FROM attempts WHERE task=?", (_digest(request.task),)).require_one()[0]:
                    raise BudgetError("duplicate_task")
            _require_capacity(
                db, grant, now, amount=sum(_upper_cost(request, limit) for request, limit in requests),
                requests=len(requests), run="", protected=False,
            )
            if grant.trading_days:
                # A day's *expected* scan cost must fit, while upper bounds apply to the entire period.
                budget = _allowance(db, grant, now)
                plan = len(requests) * _SCAN_BATCH_NUSD + _REVIEW_AND_FINALS_NUSD
                if now.date() not in grant.trading_days or budget.today_spent_nusd + plan > budget.daily_nusd:
                    raise BudgetError("budget_exhausted")

    def reserve(
        self, request: OpenAIRequest, grant: OpenAIGrant, *, attempt: int, input_limit: int,
        timeout_seconds: float = 5.0,
    ) -> Reservation:
        amount = _upper_cost(request, input_limit)
        task = _digest(request.task)
        run = _digest(request.manual_run) if request.manual_run else ""
        with self._write(timeout_seconds=timeout_seconds) as db:
            now = InShanghaiTime(self.clock())
            if not grant.permits(request, now):
                raise BudgetError("authorization_required")
            _verify_period(db, grant)
            attempts = db.run("SELECT COUNT(*) FROM attempts WHERE task=?", (task,)).require_one()[0]
            if attempt != attempts + 1 or attempt > request.max_attempts:
                raise BudgetError("duplicate_task")
            _require_capacity(db, grant, now, amount=amount, requests=1, run=run, protected=request.use_protected)
            db.run(
                """INSERT INTO attempts(starts,created,task,attempt,manual_run,model,reserved,outcome)
                   VALUES(?,?,?,?,?,?,?,'pending')""",
                (grant.starts_at.timestamp(), now.timestamp(), task, attempt, run, request.model.value, amount),
            )
            identity = db.run("SELECT last_insert_rowid()").require_one()[0]
            return Reservation(identity, task, attempt, request.model, amount)

    def settle(
        self, reservation: Reservation, outcome: str, usage: OpenAIUsage | None, *, timeout_seconds: float = 5.0
    ) -> None:
        # NULL cost preserves the reservation when the provider gave no reliable receipt.
        cost = usage.cost_nusd(reservation.model) if usage is not None else None
        with self._write(timeout_seconds=timeout_seconds) as db:
            updated = db.run(
                """UPDATE attempts SET outcome=?,cost=?,input_tokens=?,output_tokens=?,
                   cached_tokens=?,cache_write_tokens=?,search_calls=?
                   WHERE id=? AND task=? AND attempt=? AND model=? AND reserved=? AND outcome='pending'""",
                (outcome, cost, usage.input_tokens if usage else None, usage.output_tokens if usage else None,
                 usage.cached_tokens if usage else None, usage.cache_write_tokens if usage else None,
                 usage.search_calls if usage else None, reservation.identity, reservation.task_digest,
                 reservation.attempt, reservation.model.value, reservation.amount_nusd),
            )
            if updated.rowcount != 1:
                raise BudgetError("reservation_mismatch")
        if cost is not None and cost > reservation.amount_nusd:
            raise BudgetError("reservation_exceeded")


__all__ = ["BudgetError", "OpenAIBudget", "Reservation", "TradingAllowance"]
