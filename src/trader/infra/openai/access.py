"""Operator-approved, single-host access to one already provisioned credit period."""

from __future__ import annotations

import hashlib
import json
import math
import socket
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING

from trader.infra.openai.contracts import OpenAIGrant, OpenAIModel

if TYPE_CHECKING:
    from trader.infra.openai.budget import OpenAIBudget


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


@dataclass(frozen=True, slots=True)
class BoundAccess:
    binding: str = field(repr=False)
    access: LocalAccess = field(repr=False)

    @classmethod
    def bind(cls, access: LocalAccess, key: str, path: Path) -> BoundAccess:
        if not key:
            raise ValueError("unverified_local_access")
        return cls(_binding(key, path), access)


def ApproveLocalAccess(access: LocalAccess, budget: OpenAIBudget, key: str) -> None:
    """Deliberate one-time provisioning. Startup and HTTP never create credit."""
    if not access.active(budget.clock()) or not budget.matches(access.grant):
        raise ValueError("unverified_local_access")
    budget.approve(BoundAccess.bind(access, key, budget.path))


def RenewLocalAccess(
    access: LocalAccess,
    budget: OpenAIBudget,
    key: str,
    *,
    previous_authorization: str,
    verified_balance_nusd: int,
) -> None:
    """Replace the local approval and its period in one compare-and-set."""
    budget.renew(
        BoundAccess.bind(access, key, budget.path),
        previous_authorization=previous_authorization, verified_balance_nusd=verified_balance_nusd,
    )


def LoadLocalAccess(budget: OpenAIBudget, key: str, timeout_seconds: float) -> LocalAccess | None:
    if not key:
        return None
    approval = budget.approval()
    if approval is None or not approval.access.active(budget.clock()) or approval.access.timeout_seconds != timeout_seconds:
        return None
    if approval.binding != _binding(key, budget.path):
        return None
    return approval.access


__all__ = ["ApproveLocalAccess", "BoundAccess", "LoadLocalAccess", "LocalAccess", "RenewLocalAccess"]
