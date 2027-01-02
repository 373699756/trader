"""Point-in-time financial context for independent research only."""

from dataclasses import dataclass
from datetime import date, datetime
from typing import Literal


@dataclass(frozen=True, slots=True)
class SelectionFinancials:
    code: str
    report_date: date
    available_at: datetime
    source: Literal["supplier", "supplemented"]
    supplemented: tuple[str, ...]
    basic_eps: float | None
    book_value_per_share: float | None
    revenue_growth_pct: float | None
    net_profit_growth_pct: float | None
    core_profit_growth_pct: float | None
    roe_pct: float | None
    parent_net_profit: float | None
    core_net_profit: float | None


__all__ = ["SelectionFinancials"]
