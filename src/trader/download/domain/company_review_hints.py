"""Non-scoring evidence for the first intraday review."""

from dataclasses import dataclass
from datetime import date, datetime


@dataclass(frozen=True, slots=True)
class CompanyReviewHint:
    code: str
    category: str
    day: date
    observed_at: datetime
    summary: str
    source: str


__all__ = ["CompanyReviewHint"]
