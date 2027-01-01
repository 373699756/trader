"""One explicit monotonic budget for company SQL and cancellation."""

import sqlite3
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import replace
from math import isfinite
from pathlib import Path

from trader.download.domain.company_evidence import CompanySyncConfiguration
from trader.download.domain.company_sync import CompanySyncBudget, CompanySyncInterrupted
from trader.infra.sqlite_connection import SQLiteConnection, SQLiteConnectionOptions, SQLiteSession
from trader.infra.sqlite_policy import SQLiteIoPolicy


def BuildCompanyRoundBudget(configuration: CompanySyncConfiguration, deadline: float | None) -> CompanySyncBudget:
    steps = configuration.round_step_limit
    return CompanySyncBudget(
        steps, configuration.round_request_limit, None if steps is None else min(256, steps),
        float("inf") if deadline is None else deadline,
    )


class CompanySyncIoBudget:
    def __init__(self, *, deadline: float | None, monotonic: Callable[[], float], cancel_requested: Callable[[], bool]) -> None:
        if deadline is not None and not isfinite(deadline):
            raise ValueError("company_sync_io_deadline_invalid")
        self.deadline, self._monotonic, self._cancel_requested = deadline, monotonic, cancel_requested

    def stopped(self) -> bool:
        return self._cancel_requested() or (self.deadline is not None and self._monotonic() >= self.deadline)

    def check(self) -> None:
        if self.stopped():
            raise CompanySyncInterrupted("company_sync_io_budget_exhausted")

    def remaining_policy(self, policy: SQLiteIoPolicy) -> SQLiteIoPolicy:
        self.check()
        if self.deadline is None:
            return policy
        remaining = self.deadline - self._monotonic()
        self.check()
        return replace(policy, connection_timeout_seconds=min(policy.connection_timeout_seconds, remaining))

    @contextmanager
    def access(self) -> Iterator[None]:
        self.check()
        try:
            yield
            self.check()
        except sqlite3.OperationalError as exc:
            if str(exc) in {"interrupted", "database is locked"} and self.stopped():
                raise CompanySyncInterrupted("company_sync_sql_budget_exhausted") from exc
            raise

    @contextmanager
    def session(self, path: Path, options: SQLiteConnectionOptions, *, sqlite_policy: SQLiteIoPolicy,
        cancel_requested: Callable[[], bool] | None = None) -> Iterator[SQLiteConnection]:
        policy = self.remaining_policy(sqlite_policy)
        with self.access(), SQLiteSession(path, options, sqlite_policy=policy,
            cancel_requested=lambda: self.stopped() or cancel_requested is not None and cancel_requested()) as connection:
            yield connection


__all__ = ["BuildCompanyRoundBudget", "CompanySyncIoBudget"]
