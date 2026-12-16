"""Tomorrow 15:00 point-in-time terminal holdout adapter."""

from __future__ import annotations

from collections.abc import Sequence

from trader.training.domain.evaluation.terminal_holdout import (
    EvaluateTerminalHoldout,
    TerminalHoldoutEvaluation,
    TerminalHoldoutParentState,
    TerminalHoldoutReport,
    TerminalHoldoutRow,
)

TomorrowPointInTimeRow = TerminalHoldoutRow
_DEFAULT_PARENT_STATE = TerminalHoldoutParentState()


class TomorrowPointInTimeHoldoutService:
    def __init__(
        self,
        rows: Sequence[TomorrowPointInTimeRow],
        parent: TerminalHoldoutParentState = _DEFAULT_PARENT_STATE,
        *,
        action_threshold: float | None = None,
    ) -> None:
        self._rows = tuple(rows)
        self._parent = parent
        self._threshold = action_threshold

    def execute(self) -> TerminalHoldoutReport:
        return EvaluateTerminalHoldout(
            TerminalHoldoutEvaluation(
                strategy="tomorrow",
                research_identity=self._parent.research_identity("tomorrow"),
                parent_hash=self._parent.parent_hash,
                candidate_hash=self._parent.candidate_hash,
                rows=self._rows,
                parent_status=self._parent.candidate_status,
                profile_id=self._parent.profile_id,
                registration=self._parent.registration,
                action_threshold=self._threshold,
                parent_failure_reasons=self._parent.failure_reasons,
                anchor="15:00_unadjusted_point_in_time",
                bootstrap_block_days=5,
                terminal_holdout_already_opened=self._parent.already_opened,
            )
        )


__all__ = ["TomorrowPointInTimeHoldoutReport", "TomorrowPointInTimeHoldoutService", "TomorrowPointInTimeRow"]
TomorrowPointInTimeHoldoutReport = TerminalHoldoutReport
