"""Read a single publication with an explicit decision cutoff."""

from datetime import datetime
from typing import Protocol

from trader.recommendation.domain.selection.company_risk import ReviewHint, SelectionRisk


class SelectionRiskPort(Protocol):
    def summaries(self, codes: tuple[str, ...], as_of: datetime) -> tuple[SelectionRisk, ...]: ...


class ReviewRiskPort(SelectionRiskPort, Protocol):
    def hints(self, codes: tuple[str, ...], as_of: datetime) -> tuple[ReviewHint, ...]: ...


__all__ = ["ReviewRiskPort", "SelectionRiskPort"]
