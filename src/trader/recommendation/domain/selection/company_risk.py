"""Immutable Company context for GPT. Review-only observations never belong to a ranking input."""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import date, datetime

from trader.recommendation.domain.selection.financials import SelectionFinancials


def IsCompanySource(value: str) -> bool:
    return re.fullmatch(r"company:[0-9a-f]{64}", value) is not None


@dataclass(frozen=True, slots=True)
class ActiveRisk:
    kind: str
    level: int
    disclosed: date
    reduction_pct: float | None


@dataclass(frozen=True, slots=True)
class SelectionRisk:
    code: str
    source: str
    published_at: datetime
    flags: tuple[str, ...]
    gaps: tuple[str, ...]
    announcement_end: date | None
    events: tuple[ActiveRisk, ...]
    pledge_day: date | None
    pledge_pct: float | None
    unlock_end: date | None
    unlock_pct: float | None
    next_unlock: date | None


@dataclass(frozen=True, slots=True)
class IssuerContext:
    financials: SelectionFinancials | None
    risk: SelectionRisk | None


@dataclass(frozen=True, slots=True)
class ReviewHint:
    code: str
    source: str
    category: str
    day: date
    observed_at: datetime
    summary: str


__all__ = ["ActiveRisk", "IsCompanySource", "IssuerContext", "ReviewHint", "SelectionRisk"]
