"""Operator-approved, single-host access to one already provisioned credit period."""

from __future__ import annotations

import hashlib
import json
import math
import os
import socket
import stat
import tempfile
from dataclasses import dataclass, field
from datetime import date, datetime
from pathlib import Path

from trader.infra.openai.budget import BudgetError, OpenAIBudget
from trader.infra.openai.contracts import OpenAIGrant, OpenAIModel


@dataclass(frozen=True, slots=True)
class LocalAccess:
    grant: OpenAIGrant = field(repr=False)
    proxy_port: int
    scan_seconds: float
    tomorrow_seconds: float
    d25_seconds: float
    review_seconds: float
    timeout_seconds: float

    def __post_init__(self) -> None:
        durations = (self.scan_seconds, self.tomorrow_seconds, self.d25_seconds, self.review_seconds)
        if (
            type(self.proxy_port) is not int or not 1 <= self.proxy_port <= 65535
            or type(self.timeout_seconds) not in (int, float) or not 0 < self.timeout_seconds <= 180
            or any(type(v) not in (int, float) or not math.isfinite(v) or not 0 < v <= self.timeout_seconds for v in durations)
            or self.grant.models != tuple(OpenAIModel) or self.grant.search_domains
            or self.grant.verified_search_input_limit is not None or self.grant.verified_search_call_limit
            or self.grant.credit_only_verified is not True or self.grant.price_verified is not True
            or not self.grant.request_limit or not self.grant.requests_per_minute or not self.grant.trading_days
            or self.grant.protected_nusd >= self.grant.allowance_nusd
        ):
            raise ValueError("invalid_local_access")

    def active(self, now: datetime) -> bool:
        return self.grant.starts_at <= now < self.grant.expires_at


def _binding(key: str, path: Path) -> str:
    identity = (socket.gethostname(), str(path.resolve()), key)
    return hashlib.sha256(json.dumps(identity).encode()).hexdigest()


def _path(budget: OpenAIBudget) -> Path:
    return budget.path.with_name("openai_access.json")


def _payload(access: LocalAccess, budget: OpenAIBudget, key: str) -> bytes:
    grant = access.grant
    payload = {
        "binding": _binding(key, budget.path), "organization": grant.organization, "project": grant.project,
        "starts_at": grant.starts_at.isoformat(), "expires_at": grant.expires_at.isoformat(),
        "allowance_nusd": grant.allowance_nusd, "protected_nusd": grant.protected_nusd,
        "request_limit": grant.request_limit, "requests_per_minute": grant.requests_per_minute,
        "credit_only_verified": grant.credit_only_verified, "price_verified": grant.price_verified,
        "proxy_port": access.proxy_port, "scan_seconds": access.scan_seconds, "tomorrow_seconds": access.tomorrow_seconds,
        "d25_seconds": access.d25_seconds, "review_seconds": access.review_seconds,
        "timeout_seconds": access.timeout_seconds,
        "trading_days": [day.isoformat() for day in grant.trading_days],
    }
    return json.dumps(payload, allow_nan=False).encode()


def ApproveLocalAccess(access: LocalAccess, budget: OpenAIBudget, key: str) -> None:
    """Deliberate one-time provisioning. Never called by startup, discovery or HTTP."""
    if not key or not access.active(budget.clock()) or not budget.matches(access.grant):
        raise ValueError("unverified_local_access")
    with open(_path(budget), "xb", opener=_private_file) as stream:
        stream.write(_payload(access, budget, key))
        stream.flush()
        os.fsync(stream.fileno())


def _private_file(path: str, flags: int) -> int:
    return os.open(path, flags, 0o600)


def _private_contents(path: Path) -> bytes:
    info = path.lstat()
    if (
        not stat.S_ISREG(info.st_mode) or info.st_size > 4096
        or os.name == "posix" and (info.st_uid != os.getuid() or info.st_mode & 0o077)
    ):
        raise ValueError("unverified_local_access")
    return path.read_bytes()


def _replace(path: Path, contents: bytes) -> None:
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as stream:
        temporary = Path(stream.name)
        try:
            stream.write(contents)
            stream.flush()
            os.fsync(stream.fileno())
            stream.close()
            os.replace(temporary, path)
        finally:
            temporary.unlink(missing_ok=True)


def RenewLocalAccess(
    access: LocalAccess,
    budget: OpenAIBudget,
    key: str,
    *,
    previous_authorization: str,
    verified_balance_nusd: int,
) -> None:
    """Explicit balance reconciliation or a confirmed grant renewal, never automatic on the 24th."""
    path = _path(budget)
    previous = _private_contents(path)
    raw = json.loads(previous)
    grant = access.grant
    if (
        not key or not isinstance(raw, dict) or raw.get("binding") != _binding(key, budget.path)
        or raw.get("organization") != grant.organization or raw.get("project") != grant.project
        or not access.active(budget.clock())
    ):
        raise ValueError("unverified_local_access")
    current = _payload(access, budget, key)
    replaced = False
    try:
        with budget.authorize_period(
            grant, previous_authorization=previous_authorization, verified_balance_nusd=verified_balance_nusd,
        ):
            if previous != _private_contents(path):
                raise ValueError("unverified_local_access")
            _replace(path, current)
            replaced = True
    except BudgetError:
        if replaced and _private_contents(path) == current:
            _replace(path, previous)
        raise


def LoadLocalAccess(budget: OpenAIBudget, key: str, timeout_seconds: float) -> LocalAccess | None:
    path = _path(budget)
    try:
        if not key:
            return None
        raw = json.loads(_private_contents(path))
        if not isinstance(raw, dict) or raw.pop("binding") != _binding(key, budget.path):
            return None
        grant = OpenAIGrant(
            organization=raw.pop("organization"), project=raw.pop("project"),
            starts_at=datetime.fromisoformat(raw.pop("starts_at")), expires_at=datetime.fromisoformat(raw.pop("expires_at")),
            allowance_nusd=raw.pop("allowance_nusd"), protected_nusd=raw.pop("protected_nusd"),
            request_limit=raw.pop("request_limit"), requests_per_minute=raw.pop("requests_per_minute"),
            price_verified=raw.pop("price_verified"), credit_only_verified=raw.pop("credit_only_verified"),
            models=tuple(OpenAIModel),
            trading_days=tuple(date.fromisoformat(day) for day in raw.pop("trading_days")),
        )
        access = LocalAccess(grant=grant, **raw)
        if access.timeout_seconds == timeout_seconds and access.active(budget.clock()) and budget.matches(grant):
            return access
    except (OSError, KeyError, TypeError, ValueError, RecursionError, OverflowError):
        return None
    return None
