"""Admit each physical request once, sharing the same private grant across processes."""

from __future__ import annotations

import hashlib
from bisect import bisect_left, bisect_right
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, replace
from datetime import datetime
from pathlib import Path

from trader.infra.clock.shanghai import InShanghaiTime
from trader.infra.openai.access import BoundAccess
from trader.infra.openai.contracts import OpenAIGrant, OpenAIModel, OpenAIRequest, OpenAIUsage
from trader.infra.openai.ledger import (
    LedgerAttempt,
    LedgerPeriod,
    LedgerSnapshot,
    LockedLedger,
    ReadLedger,
    WriteLedger,
)
from trader.infra.process_lock import ProcessLockError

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


def _verify_period(ledger: LedgerSnapshot, grant: OpenAIGrant) -> None:
    if ledger.periods[-1] != LedgerPeriod.verified(grant):
        raise BudgetError("period_unverified")


def _upper_cost(request: OpenAIRequest, input_limit: int) -> int:
    # No discounts presumed. Include every allowed tool call and its possible input.
    return OpenAIUsage(input_limit, request.max_output_tokens, 0, input_limit, request.max_search_calls).cost_nusd(request.model)


def _allowance(ledger: LedgerSnapshot, grant: OpenAIGrant, now: datetime) -> TradingAllowance:
    rows = ledger.current
    midnight = now.replace(hour=0, minute=0, second=0, microsecond=0).timestamp()
    spent = sum(row.charge for row in rows)
    today = sum(row.charge for row in rows if row.created >= midnight)
    manual = sum(row.charge for row in rows if row.manual_run)
    days = grant.trading_days
    sessions = len(days) - bisect_left(days, now.date())
    available = grant.allowance_nusd - spent - grant.protected_nusd
    daily = max(0, available + today) // sessions if sessions else 0
    accrued = bisect_right(days, now.date()) * _MANUAL_SESSION_NUSD
    return TradingAllowance(max(0, available), sessions, daily, today, max(0, min(accrued - manual, available)))


def _require_capacity(
    ledger: LedgerSnapshot, grant: OpenAIGrant, now: datetime, *, amount: int, requests: int, run: str, protected: bool,
) -> None:
    # Unknown fees count in full for the entire verified period.
    rows = ledger.current
    if any(row.blocked for row in rows):
        raise BudgetError("reconciliation_required")
    count = sum(row.outcome != "unsent" for row in rows)
    since = now.timestamp() - 60
    recent = sum(row.created > since and row.outcome != "unsent" for row in ledger.attempts)
    spent = sum(row.charge for row in rows)
    manual = sum(row.charge for row in rows if row.manual_run == run)
    if count + requests > grant.request_limit:
        raise BudgetError("request_limit")
    if recent + requests > grant.requests_per_minute:
        raise BudgetError("rate_limit")
    floor = 0 if protected else grant.protected_nusd
    if spent + amount + floor > grant.allowance_nusd:
        raise BudgetError("budget_exhausted")
    if run and (manual + amount > _MANUAL_LIMIT_NUSD or (
        grant.trading_days and amount > _allowance(ledger, grant, now).manual_remaining_nusd
    )):
        raise BudgetError("manual_limit")


@dataclass(frozen=True, slots=True)
class OpenAIBudget:
    path: Path
    clock: Callable[[], datetime]

    def _read(self) -> LedgerSnapshot:
        try:
            return ReadLedger(self.path)
        except (OSError, KeyError, TypeError, ValueError, RecursionError, OverflowError) as exc:
            raise BudgetError("ledger_unavailable") from exc

    def matches(self, grant: OpenAIGrant) -> bool:
        try:
            ledger = self._read()
            _verify_period(ledger, grant)
            return not any(row.blocked for row in ledger.current)
        except BudgetError:
            return False

    def approval(self) -> BoundAccess | None:
        try:
            ledger = self._read()
            return None if any(row.blocked for row in ledger.current) else ledger.approval
        except BudgetError:
            return None

    @contextmanager
    def _locked(self, timeout_seconds: float = 5.0, *, initialize: bool = False) -> Iterator[None]:
        if not initialize and not self.path.is_file():
            raise BudgetError("ledger_unavailable")
        try:
            with LockedLedger(self.path, timeout_seconds):
                yield
        except FileExistsError:
            raise
        except (OSError, ValueError, ProcessLockError) as exc:
            raise BudgetError("ledger_unavailable") from exc

    def initialize(self, grant: OpenAIGrant) -> None:
        """Operator-only enrollment. Never repair or replace an unreadable ledger."""
        if grant.price_verified is not True or grant.credit_only_verified is not True:
            raise BudgetError("authorization_required")
        with self._locked(initialize=True):
            if self.path.exists() or self.path.is_symlink():
                _verify_period(self._read(), grant)
            else:
                WriteLedger(self.path, LedgerSnapshot(None, (LedgerPeriod.verified(grant),), ()))

    def approve(self, approval: BoundAccess) -> None:
        with self._locked():
            ledger = self._read()
            _verify_period(ledger, approval.access.grant)
            if ledger.approval is not None:
                raise FileExistsError("host_already_approved")
            if not approval.access.active(self.clock()) or any(row.blocked for row in ledger.current):
                raise BudgetError("authorization_required")
            WriteLedger(self.path, replace(ledger, approval=approval))

    def renew(
        self, approval: BoundAccess, *, previous_authorization: str, verified_balance_nusd: int,
    ) -> None:
        """Keep every attempt, including unknown costs, while replacing the verified grant."""
        grant = approval.access.grant
        if (
            type(verified_balance_nusd) is not int or verified_balance_nusd <= grant.protected_nusd
            or grant.allowance_nusd > 100_000_000_000 or grant.protected_nusd != 1_000_000_000
        ):
            raise BudgetError("authorization_required")
        with self._locked():
            ledger = self._read()
            prior = ledger.approval
            if (
                prior is None or prior.binding != approval.binding or not approval.access.active(self.clock())
                or prior.access.grant.organization != grant.organization or prior.access.grant.project != grant.project
            ):
                raise BudgetError("authorization_required")
            current = ledger.periods[-1]
            if current.authorization != previous_authorization:
                raise BudgetError("period_unverified")
            rows = ledger.current
            if any(row.outcome == "pending" or row.blocked for row in rows):
                raise BudgetError("reconciliation_required")
            period = LedgerPeriod.verified(grant)
            if current.starts == period.starts and current.expires == period.expires:
                if grant.allowance_nusd != verified_balance_nusd + sum(row.cost or 0 for row in rows):
                    raise BudgetError("period_unverified")
                periods = (*ledger.periods[:-1], period)
            elif period.starts >= current.expires and grant.allowance_nusd == verified_balance_nusd:
                periods = (*ledger.periods, period)
            else:
                raise BudgetError("period_unverified")
            WriteLedger(self.path, LedgerSnapshot(approval, periods, ledger.attempts))

    def allowance(self, grant: OpenAIGrant) -> TradingAllowance:
        now = InShanghaiTime(self.clock())
        if not grant.starts_at <= now < grant.expires_at:
            raise BudgetError("period_unverified")
        ledger = self._read()
        _verify_period(ledger, grant)
        return _allowance(ledger, grant, now)

    def require_coverage(
        self, requests: tuple[tuple[OpenAIRequest, int], ...], grant: OpenAIGrant, *, timeout_seconds: float,
    ) -> None:
        """Check the first physical attempt of each distinct automatic batch, without booking any credit."""
        if (
            not requests or len({_digest(request.task) for request, _ in requests}) != len(requests)
            or any(request.manual_run or request.use_protected for request, _ in requests)
        ):
            raise BudgetError("invalid_coverage_request")
        with self._locked(timeout_seconds):
            ledger = self._read()
            now = InShanghaiTime(self.clock())
            _verify_period(ledger, grant)
            recorded = {row.task for row in ledger.attempts}
            for request, _ in requests:
                if not grant.permits(request, now):
                    raise BudgetError("authorization_required")
                if _digest(request.task) in recorded:
                    raise BudgetError("duplicate_task")
            _require_capacity(
                ledger, grant, now, amount=sum(_upper_cost(request, limit) for request, limit in requests),
                requests=len(requests), run="", protected=False,
            )
            if grant.trading_days:
                budget = _allowance(ledger, grant, now)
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
        with self._locked(timeout_seconds):
            ledger = self._read()
            now = InShanghaiTime(self.clock())
            if not grant.permits(request, now):
                raise BudgetError("authorization_required")
            _verify_period(ledger, grant)
            if attempt != sum(row.task == task for row in ledger.attempts) + 1 or attempt > request.max_attempts:
                raise BudgetError("duplicate_task")
            _require_capacity(ledger, grant, now, amount=amount, requests=1, run=run, protected=request.use_protected)
            row = LedgerAttempt(
                len(ledger.attempts) + 1, grant.starts_at.timestamp(), now.timestamp(), task, attempt, run,
                request.model.value, amount, "pending", None, None, None, None, None, None,
            )
            WriteLedger(self.path, replace(ledger, attempts=(*ledger.attempts, row)))
            return Reservation(row.id, task, attempt, request.model, amount)

    def settle(
        self, reservation: Reservation, outcome: str, usage: OpenAIUsage | None, *, timeout_seconds: float = 5.0,
    ) -> None:
        cost = usage.cost_nusd(reservation.model) if usage is not None else None
        with self._locked(timeout_seconds):
            ledger = self._read()
            pos = reservation.identity - 1
            if not 0 <= pos < len(ledger.attempts):
                raise BudgetError("reservation_mismatch")
            row = ledger.attempts[pos]
            if (
                row.outcome != "pending" or outcome == "pending" or row.task != reservation.task_digest
                or row.attempt != reservation.attempt or row.reserved != reservation.amount_nusd
                or row.model != reservation.model.value
            ):
                raise BudgetError("reservation_mismatch")
            receipt = replace(
                row, outcome=outcome, cost=cost,
                input_tokens=usage.input_tokens if usage else None, output_tokens=usage.output_tokens if usage else None,
                cached_tokens=usage.cached_tokens if usage else None,
                cache_write_tokens=usage.cache_write_tokens if usage else None, search_calls=usage.search_calls if usage else None,
            )
            attempts = (*ledger.attempts[:pos], receipt, *ledger.attempts[pos + 1:])
            WriteLedger(self.path, replace(ledger, attempts=attempts))
        if cost is not None and cost > reservation.amount_nusd:
            raise BudgetError("reservation_exceeded")


__all__ = ["BudgetError", "OpenAIBudget", "Reservation", "TradingAllowance"]
