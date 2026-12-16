"""Read-only, hash-bound conclusion for the Tomorrow/D25 terminal reports."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Literal

from trader.training.domain.evaluation.research_identity import CanonicalResearchHash
from trader.training.domain.evaluation.terminal_holdout import (
    TerminalHoldoutMetrics,
    TerminalHoldoutReport,
    TerminalStatus,
)

CrossStrategyStatus = Literal["historical_data_insufficient", "historical_rejected", "historical_validated"]


def _combined_status(tomorrow: TerminalHoldoutReport, d25: TerminalHoldoutReport) -> CrossStrategyStatus:
    if tomorrow.status == d25.status == "historical_validated":
        return "historical_validated"
    if "historical_data_insufficient" in (tomorrow.status, d25.status):
        return "historical_data_insufficient"
    return "historical_rejected"


@dataclass(frozen=True)
class CrossStrategyConclusion:
    tomorrow: TerminalHoldoutReport
    d25: TerminalHoldoutReport
    status: CrossStrategyStatus
    report_hashes: tuple[tuple[str, str], ...]
    production_authority: bool = False
    content_hash: str = field(init=False)

    def __post_init__(self) -> None:
        reports = (self.tomorrow, self.d25)
        if tuple(report.strategy for report in reports) != ("tomorrow", "d25"):
            raise ValueError("cross-strategy conclusion requires reports in fixed strategy order")
        if self.tomorrow.profile_id != self.d25.profile_id:
            raise ValueError("cross-strategy conclusion cannot mix scoring profiles")
        expected = tuple((report.strategy, report.content_hash) for report in reports)
        if self.report_hashes != expected:
            raise ValueError("cross-strategy conclusion must bind each report hash")
        if self.tomorrow.evidence_hash != self.d25.evidence_hash:
            raise ValueError("cross-strategy conclusion cannot mix terminal evidence")
        if self.status != _combined_status(*reports):
            raise ValueError("cross-strategy conclusion status is invalid")
        if self.production_authority:
            raise ValueError("cross-strategy conclusion cannot authorize production")
        object.__setattr__(self, "content_hash", CanonicalResearchHash(self))

    @property
    def strategy_statuses(self) -> tuple[tuple[str, TerminalStatus], ...]:
        return tuple((report.strategy, report.status) for report in (self.tomorrow, self.d25))

    @property
    def strategy_metrics(self) -> tuple[tuple[str, TerminalHoldoutMetrics], ...]:
        """Expose each strategy's metrics without merging failures or row counts."""

        return tuple((report.strategy, report.metrics) for report in (self.tomorrow, self.d25))


class CrossStrategyConclusionService:
    """Combine sealed reports without averaging away a failed strategy."""

    def execute(
        self,
        tomorrow: TerminalHoldoutReport,
        d25: TerminalHoldoutReport,
    ) -> CrossStrategyConclusion:
        reports = (tomorrow, d25)
        if any(report.production_authority for report in reports):
            raise ValueError("cross-strategy conclusion accepts research-only reports")
        return CrossStrategyConclusion(
            tomorrow=tomorrow,
            d25=d25,
            status=_combined_status(*reports),
            report_hashes=tuple((report.strategy, report.content_hash) for report in reports),
        )


__all__ = ["CrossStrategyConclusion", "CrossStrategyConclusionService", "CrossStrategyStatus"]
