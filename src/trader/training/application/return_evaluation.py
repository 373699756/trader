"""Identify one requested development trial and its locked, pre-holdout dates."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date

from trader.recommendation.domain.publication.models import Strategy
from trader.recommendation.domain.scoring.profile_identity import ScoringProfileId
from trader.training.domain.evaluation.history_qualification import HistoryQualification
from trader.training.domain.evaluation.return_metrics import ReturnReport
from trader.training.domain.evaluation.study_schedule import StudySplit


@dataclass(frozen=True, slots=True)
class ReturnEvaluation:
    profile: ScoringProfileId
    strategy: Strategy
    fitting_days: int
    evaluation_days: int
    prior_sessions: int
    available_sessions: int
    maximum_evaluation_days: int
    holdout_start: date | None
    universe_size: int
    snapshot_hash: str
    plan_hash: str
    implementation_hash: str
    split: StudySplit | None
    workspace_bytes: int | None
    capacity_bytes: int
    issue: str | None
    tomorrow_raw_qfq_conflicts: int | None = None
    qualification: HistoryQualification | None = None
    trials: tuple[ReturnReport, ...] = ()
