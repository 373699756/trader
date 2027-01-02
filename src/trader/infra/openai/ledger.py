"""Private, atomic JSON snapshots of host approval and append-only request accounting."""

from __future__ import annotations

import hashlib
import json
import math
import os
import re
import stat
import time
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import asdict, dataclass, field
from datetime import date, datetime
from pathlib import Path

from trader.infra.atomic_files.json import AtomicWriteJson
from trader.infra.openai.access import BoundAccess, LocalAccess
from trader.infra.openai.contracts import OpenAIGrant, OpenAIModel, OpenAIUsage
from trader.infra.process_lock import ProcessLock, ProcessLockError
from trader.infra.regular_file import ReadRegularFile
from trader.infra.serialization.fields import IsFiniteNumber, IsInteger, IsSha256Text

_MAX_BYTES = 64 * 1024 * 1024
_RECONCILE = frozenset({"quota", "account_mismatch", "invalid_receipt", "model_mismatch", "usage_exceeded"})
_OUTCOMES = _RECONCILE.union({
    "pending", "unsent", "completed", "schema_error", "cancelled", "timeout", "connection_error",
    "transport_error", "deadline", "authentication", "temporary_limit", "server_error", "request_rejected",
    "incomplete", "invalid_output", "refusal", "missing_output",
})


@dataclass(frozen=True, slots=True)
class LedgerPeriod:
    starts: float
    expires: float
    authorization: str = field(repr=False)

    def __post_init__(self) -> None:
        if (
            not IsFiniteNumber(self.starts) or not IsFiniteNumber(self.expires) or self.starts >= self.expires
            or not IsSha256Text(self.authorization)
        ):
            raise ValueError("invalid_budget_period")

    @classmethod
    def verified(cls, grant: OpenAIGrant) -> LedgerPeriod:
        authorization = hashlib.sha256(json.dumps((
            grant.organization, grant.project, grant.allowance_nusd, grant.protected_nusd,
            grant.request_limit, grant.requests_per_minute, sorted(item.value for item in grant.models),
            sorted(grant.search_domains), grant.verified_search_input_limit, grant.verified_search_call_limit,
            tuple(day.isoformat() for day in grant.trading_days),
        )).encode()).hexdigest()
        return cls(grant.starts_at.timestamp(), grant.expires_at.timestamp(), authorization)


@dataclass(frozen=True, slots=True)
class LedgerAttempt:
    id: int
    starts: float
    created: float
    task: str
    attempt: int
    manual_run: str
    model: str
    reserved: int
    outcome: str
    cost: int | None
    input_tokens: int | None
    output_tokens: int | None
    cached_tokens: int | None
    cache_write_tokens: int | None
    search_calls: int | None

    def __post_init__(self) -> None:
        if (
            not IsInteger(self.id) or self.id < 1 or not IsFiniteNumber(self.starts) or not IsFiniteNumber(self.created)
            or not IsSha256Text(self.task) or not IsInteger(self.attempt) or not 1 <= self.attempt <= 3
            or self.manual_run != "" and not IsSha256Text(self.manual_run)
            or not isinstance(self.model, str) or not re.fullmatch(r"[a-z0-9.-]{1,80}", self.model)
            or not IsInteger(self.reserved) or not 0 < self.reserved < 2**63 or self.outcome not in _OUTCOMES
        ):
            raise ValueError("invalid_budget_attempt")
        if self.cost is None:
            if self.outcome in ("completed", "unsent") or any(value is not None for value in (
                self.input_tokens, self.output_tokens, self.cached_tokens, self.cache_write_tokens, self.search_calls,
            )):
                raise ValueError("invalid_budget_receipt")
            return
        if (
            self.outcome == "pending" or not IsInteger(self.cost) or not 0 <= self.cost < 2**63
            or self.input_tokens is None or self.output_tokens is None or self.cached_tokens is None
            or self.cache_write_tokens is None or self.search_calls is None
        ):
            raise ValueError("invalid_budget_receipt")
        usage = OpenAIUsage(
            self.input_tokens, self.output_tokens, self.cached_tokens, self.cache_write_tokens, self.search_calls,
        )
        if self.outcome == "unsent" and (self.cost or usage != OpenAIUsage(0, 0, 0, 0, 0)):
            raise ValueError("invalid_unsent_receipt")

    @property
    def charge(self) -> int:
        return self.cost if self.cost is not None else self.reserved

    @property
    def blocked(self) -> bool:
        return self.outcome in _RECONCILE or self.charge > self.reserved


@dataclass(frozen=True, slots=True)
class LedgerSnapshot:
    approval: BoundAccess | None
    periods: tuple[LedgerPeriod, ...]
    attempts: tuple[LedgerAttempt, ...]

    def __post_init__(self) -> None:
        if not self.periods or any(a.expires > b.starts for a, b in zip(self.periods, self.periods[1:], strict=False)):
            raise ValueError("invalid_budget_periods")
        if self.approval is not None and (
            not IsSha256Text(self.approval.binding)
            or self.periods[-1] != LedgerPeriod.verified(self.approval.access.grant)
        ):
            raise ValueError("invalid_budget_approval")
        expiries = {period.starts: period.expires for period in self.periods}
        counts: dict[str, int] = {}
        for index, row in enumerate(self.attempts, 1):
            if (
                row.id != index or row.starts not in expiries or not row.starts <= row.created < expiries[row.starts]
                or row.attempt != counts.get(row.task, 0) + 1
            ):
                raise ValueError("invalid_budget_sequence")
            counts[row.task] = row.attempt

    @property
    def current(self) -> tuple[LedgerAttempt, ...]:
        return tuple(row for row in self.attempts if row.starts == self.periods[-1].starts)


def _approval(raw: object) -> BoundAccess | None:
    if raw is None:
        return None
    if not isinstance(raw, dict) or set(raw) != {"binding", "access"} or not isinstance(raw["access"], dict):
        raise ValueError("invalid_budget_approval")
    settings = raw["access"]
    grant = settings.pop("grant")
    if not isinstance(grant, dict) or not isinstance(grant["trading_days"], list):
        raise ValueError("invalid_budget_grant")
    verified = OpenAIGrant(
        starts_at=datetime.fromisoformat(grant.pop("starts_at")), expires_at=datetime.fromisoformat(grant.pop("expires_at")),
        trading_days=tuple(date.fromisoformat(day) for day in grant.pop("trading_days")),
        models=tuple(OpenAIModel(name) for name in grant.pop("models")),
        **grant,
    )
    return BoundAccess(raw["binding"], LocalAccess(verified, **settings))


def _unique(items: list[tuple[str, object]]) -> dict[str, object]:
    obj = dict(items)
    if len(obj) != len(items):
        raise ValueError("duplicate_ledger_field")
    return obj


def _payload(snapshot: LedgerSnapshot) -> dict[str, object]:
    approval = snapshot.approval
    local = None
    if approval is not None:
        access = approval.access
        grant = access.grant
        local = {
            "binding": approval.binding,
            "access": {
                "proxy_port": access.proxy_port, "scan_seconds": access.scan_seconds,
                "tomorrow_seconds": access.tomorrow_seconds, "d25_seconds": access.d25_seconds,
                "review_seconds": access.review_seconds, "timeout_seconds": access.timeout_seconds,
                "grant": {
                    "organization": grant.organization, "project": grant.project,
                    "starts_at": grant.starts_at.isoformat(), "expires_at": grant.expires_at.isoformat(),
                    "allowance_nusd": grant.allowance_nusd, "protected_nusd": grant.protected_nusd,
                    "request_limit": grant.request_limit, "requests_per_minute": grant.requests_per_minute,
                    "credit_only_verified": grant.credit_only_verified, "price_verified": grant.price_verified,
                    "trading_days": [day.isoformat() for day in grant.trading_days],
                    "models": [model.value for model in grant.models],
                },
            },
        }
    return {
        "approval": local, "periods": [asdict(item) for item in snapshot.periods],
        "attempts": [asdict(item) for item in snapshot.attempts],
    }


def _checksum(payload: dict[str, object]) -> str:
    body = json.dumps(payload, allow_nan=False, sort_keys=True, separators=(",", ":")).encode()
    if len(body) + 128 > _MAX_BYTES:
        raise ValueError("ledger_capacity_exceeded")
    return hashlib.sha256(body).hexdigest()


def _private_file(path: Path) -> None:
    mode = path.lstat()
    if (
        not stat.S_ISREG(mode.st_mode) or mode.st_nlink != 1
        or os.name == "posix" and (mode.st_uid != os.getuid() or mode.st_mode & 0o077)
    ):
        raise ValueError("ledger_file_not_private")


def _safe_directory(path: Path) -> None:
    if ".." in path.parts or any(parent.is_symlink() for parent in path.parents):
        raise ValueError("ledger_directory_invalid")


def ReadLedger(path: Path) -> LedgerSnapshot:
    """Read without creating the lock or any files during startup and diagnostics."""
    _safe_directory(path)
    _private_file(path)
    try:
        raw = ReadRegularFile(path, maximum_bytes=_MAX_BYTES)
    except ValueError:
        # Another task may have atomically replaced the snapshot during this read.
        _private_file(path)
        raw = ReadRegularFile(path, maximum_bytes=_MAX_BYTES)
    doc = json.loads(raw.decode("utf-8"), object_pairs_hook=_unique)
    if (
        not isinstance(doc, dict) or set(doc) != {"approval", "periods", "attempts", "sha256"}
        or not isinstance(doc["periods"], list) or not isinstance(doc["attempts"], list)
        or doc.pop("sha256") != _checksum(doc)
    ):
        raise ValueError("invalid_budget_document")
    return LedgerSnapshot(
        _approval(doc["approval"]), tuple(LedgerPeriod(**row) for row in doc["periods"]),
        tuple(LedgerAttempt(**row) for row in doc["attempts"]),
    )


def WriteLedger(path: Path, snapshot: LedgerSnapshot) -> None:
    """The caller retains the per-ledger process lock until directory sync returns."""
    payload = _payload(snapshot)
    payload["sha256"] = _checksum(payload)
    AtomicWriteJson(path, payload)


@contextmanager
def LockedLedger(path: Path, timeout_seconds: float) -> Iterator[None]:
    """A separate stable inode serializes updates that replace the JSON inode."""
    _safe_directory(path)
    if not math.isfinite(timeout_seconds) or timeout_seconds < 0:
        raise ValueError("invalid_ledger_timeout")
    limit = time.monotonic() + min(timeout_seconds, 5.0)
    lock_path = path.with_name(f".{path.stem}.lock")
    lock = ProcessLock(lock_path, label="openai")
    while True:
        if lock_path.is_symlink() or lock_path.exists():
            _private_file(lock_path)
        try:
            lock.acquire()
            break
        except ProcessLockError:
            remaining = limit - time.monotonic()
            if remaining <= 0:
                raise
            time.sleep(min(0.01, remaining))
    try:
        yield
    finally:
        lock.release()


__all__ = ["LedgerAttempt", "LedgerPeriod", "LedgerSnapshot", "LockedLedger", "ReadLedger", "WriteLedger"]
