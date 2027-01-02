"""Read the financial context of a captured market without changing any scores."""

from datetime import datetime
from typing import Protocol

from trader.recommendation.domain.selection.financials import SelectionFinancials


class SelectionFinancialsPort(Protocol):
    def financials(self, codes: tuple[str, ...], as_of: datetime) -> tuple[SelectionFinancials, ...]: ...


__all__ = ["SelectionFinancialsPort"]
