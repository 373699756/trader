"""Tomorrow terminal holdout report publication."""

from pathlib import Path

from trader.training.infra.research.terminal_holdout_reports import (
    TerminalHoldoutReportConflictError,
    TerminalHoldoutReportIndex,
)


class TomorrowHoldoutReportIndex(TerminalHoldoutReportIndex):
    def __init__(self, root: Path):
        super().__init__(root, strategy="tomorrow")


__all__ = ["TomorrowHoldoutReportIndex", "TerminalHoldoutReportConflictError"]
