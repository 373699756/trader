"""D25 15:00 point-in-time terminal holdout adapter."""

from __future__ import annotations

from collections.abc import Sequence

from trader.recommendation.domain.scoring.profile_identity import LEARNED_RANK_SCORE_SCALE
from trader.training.domain.evaluation.terminal_holdout import (
    EvaluateTerminalHoldout,
    TerminalHoldoutEvaluation,
    TerminalHoldoutParentState,
    TerminalHoldoutReport,
    TerminalHoldoutRow,
)

D25TerminalRow = TerminalHoldoutRow
_DEFAULT_PARENT_STATE = TerminalHoldoutParentState()


class D25TerminalHoldoutService:
    def __init__(
        self,
        rows: Sequence[D25TerminalRow],
        parent: TerminalHoldoutParentState = _DEFAULT_PARENT_STATE,
        *,
        action_threshold: float | None = None,
    ) -> None:
        self._rows = tuple(rows)
        self._parent = parent
        self._threshold = action_threshold

    def execute(self) -> TerminalHoldoutReport:
        registration = self._parent.registration
        event_rank_model_hash = (
            registration.candidate_components[0].model_hash
            if registration is not None and registration.profile_id == self._parent.profile_id
            and registration.candidate_score_scale == LEARNED_RANK_SCORE_SCALE else None
        )
        return EvaluateTerminalHoldout(
            TerminalHoldoutEvaluation(
                strategy="d25",
                research_identity=self._parent.research_identity("d25"),
                parent_hash=self._parent.parent_hash,
                candidate_hash=self._parent.candidate_hash,
                rows=self._rows,
                event_rank_model_hash=event_rank_model_hash,
                parent_status=self._parent.candidate_status,
                profile_id=self._parent.profile_id,
                registration=self._parent.registration,
                action_threshold=self._threshold,
                parent_failure_reasons=self._parent.failure_reasons,
                anchor="15:00_unadjusted_point_in_time",
                bootstrap_block_days=10,
                terminal_holdout_already_opened=self._parent.already_opened,
            )
        )


__all__ = ["D25TerminalHoldoutReport", "D25TerminalHoldoutService", "D25TerminalRow"]
D25TerminalHoldoutReport = TerminalHoldoutReport
