"""Typed long-watchlist group metadata for the Long projection."""

from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import date, datetime
from zoneinfo import ZoneInfo

_SHANGHAI = ZoneInfo("Asia/Shanghai")


@dataclass(frozen=True, slots=True)
class LongFilingEvidence:
    """Manually verified issuer figures. Growth rates require positive prior-year bases."""

    report_date: date
    disclosed_at: datetime
    verified_at: datetime
    source: str
    quarter_parent_profit: float | None = None
    quarter_core_profit: float | None = None
    cash_flow: float | None = None
    debt_ratio_pct: float | None = None
    previous_cash_flow: float | None = None
    previous_debt_ratio_pct: float | None = None
    quarter_revenue_growth_pct: float | None = None
    quarter_core_growth_pct: float | None = None
    prior_quarter_revenue_growth_pct: float | None = None
    prior_quarter_core_growth_pct: float | None = None
    revenue_growth_pct: float | None = None
    book_value_per_share: float | None = None
    positive_bases_confirmed: bool = False

    def __post_init__(self) -> None:
        if type(self.report_date) is not date or (self.report_date.month, self.report_date.day) not in {
            (3, 31), (6, 30), (9, 30), (12, 31),
        }:
            raise ValueError("report_date must be a calendar quarter end")
        if not isinstance(self.source, str) or not self.source.strip():
            raise ValueError("source must identify the issuer disclosure")
        for timestamp in (self.disclosed_at, self.verified_at):
            if not isinstance(timestamp, datetime) or timestamp.utcoffset() is None:
                raise ValueError("disclosed_at and verified_at must include a time zone")
        disclosed = self.disclosed_at.astimezone(_SHANGHAI)
        verified = self.verified_at.astimezone(_SHANGHAI)
        if disclosed.date() < self.report_date or verified < disclosed:
            raise ValueError("expected report_date <= disclosed_at <= verified_at")
        object.__setattr__(self, "disclosed_at", disclosed)
        object.__setattr__(self, "verified_at", verified)
        figures = (
            self.quarter_parent_profit, self.quarter_core_profit, self.cash_flow, self.debt_ratio_pct,
            self.previous_cash_flow, self.previous_debt_ratio_pct, self.quarter_revenue_growth_pct,
            self.quarter_core_growth_pct, self.prior_quarter_revenue_growth_pct, self.prior_quarter_core_growth_pct,
            self.revenue_growth_pct, self.book_value_per_share,
        )
        if any(
            value is not None and (type(value) not in (int, float) or not math.isfinite(value)) for value in figures
        ):
            raise ValueError("filing figures must be finite numbers")
        if any(value is not None and value < 0 for value in (self.debt_ratio_pct, self.previous_debt_ratio_pct)):
            raise ValueError("asset-liability ratios must be nonnegative")


@dataclass(frozen=True)
class LongWatchItemDefinition:
    code: str
    name: str
    industry: str
    selected_on: date
    selection_price: float
    filing: LongFilingEvidence | None = None


@dataclass(frozen=True)
class LongGroupSectionDefinition:
    source_section: str
    codes: tuple[str, ...]

    def __post_init__(self) -> None:
        object.__setattr__(self, "codes", tuple(self.codes))


@dataclass(frozen=True)
class LongGroupDefinition:
    name: str
    category: str
    codes: tuple[str, ...]
    source: str = ""
    source_section: str = "current_leaders"
    sections: tuple[LongGroupSectionDefinition, ...] = ()

    def __post_init__(self) -> None:
        object.__setattr__(self, "codes", tuple(self.codes))
        object.__setattr__(self, "sections", tuple(self.sections))


__all__ = ["LongFilingEvidence", "LongGroupDefinition", "LongGroupSectionDefinition", "LongWatchItemDefinition"]
