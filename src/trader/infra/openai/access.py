"""Operator-approved, single-host access to one already provisioned credit period."""

from __future__ import annotations

import hashlib
import json
import math
import os
import socket
import stat
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

from trader.infra.openai.budget import OpenAIBudget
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
            or not self.grant.request_limit or not self.grant.requests_per_minute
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


def ApproveLocalAccess(access: LocalAccess, budget: OpenAIBudget, key: str) -> None:
    """Deliberate one-time provisioning. Never called by startup, discovery or HTTP."""
    if not key or not access.active(budget.clock()) or not budget.matches(access.grant):
        raise ValueError("unverified_local_access")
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
    }
    with open(_path(budget), "x", encoding="utf-8", opener=_private_file) as stream:
        json.dump(payload, stream, allow_nan=False)
        stream.flush()
        os.fsync(stream.fileno())


def _private_file(path: str, flags: int) -> int:
    return os.open(path, flags, 0o600)


def LoadLocalAccess(budget: OpenAIBudget, key: str, timeout_seconds: float) -> LocalAccess | None:
    path = _path(budget)
    try:
        info = path.lstat()
        if not key or not stat.S_ISREG(info.st_mode) or info.st_size > 4096:
            return None
        if os.name == "posix" and (info.st_uid != os.getuid() or info.st_mode & 0o077):
            return None
        raw = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(raw, dict) or raw.pop("binding") != _binding(key, budget.path):
            return None
        grant = OpenAIGrant(
            organization=raw.pop("organization"), project=raw.pop("project"),
            starts_at=datetime.fromisoformat(raw.pop("starts_at")), expires_at=datetime.fromisoformat(raw.pop("expires_at")),
            allowance_nusd=raw.pop("allowance_nusd"), protected_nusd=raw.pop("protected_nusd"),
            request_limit=raw.pop("request_limit"), requests_per_minute=raw.pop("requests_per_minute"),
            price_verified=raw.pop("price_verified"), credit_only_verified=raw.pop("credit_only_verified"),
            models=tuple(OpenAIModel),
        )
        access = LocalAccess(grant=grant, **raw)
        if access.timeout_seconds == timeout_seconds and access.active(budget.clock()) and budget.matches(grant):
            return access
    except (OSError, KeyError, TypeError, ValueError, RecursionError, OverflowError):
        return None
    return None
