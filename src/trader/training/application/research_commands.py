"""Immutable offline research commands passed to the composition root."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from pathlib import Path
from typing import TYPE_CHECKING, Literal, TypeAlias

if TYPE_CHECKING:
    from trader.recommendation.domain.scoring.profile_identity import ScoringProfileId
    from trader.training.application.daily_study import DailyStudyReport
    from trader.training.application.capability_completion import CapabilityExecution
    from trader.training.application.company_replay import CompanyReplayReport
    from trader.training.application.cross_strategy_conclusion import CrossStrategyConclusion
    from trader.training.application.research_baseline import ResearchBaseline
    from trader.training.application.selection_execution import SelectionResearchExecution
    from trader.training.application.terminal_holdout_execution import TerminalPreflightReport
    from trader.training.domain.evaluation.historical_industry_facts import HistoricalIndustryDatasetReport
    from trader.training.domain.evaluation.point_in_time_data_qualification import PointInTimeDataQualificationReport

    ResearchEvidenceResult: TypeAlias = (
        CapabilityExecution
        | CompanyReplayReport
        | CrossStrategyConclusion
        | HistoricalIndustryDatasetReport
        | PointInTimeDataQualificationReport
        | ResearchBaseline
        | DailyStudyReport
        | SelectionResearchExecution
        | TerminalPreflightReport
    )


@dataclass(frozen=True)
class CapabilityCommand:
    runtime_dir: Path
    artifact_dir: Path
    code: str
    anchor_date: date
    timeout_seconds: float


@dataclass(frozen=True)
class QualificationCommand:
    history_root: Path
    code: str
    anchor_date: date
    timeout_seconds: float


@dataclass(frozen=True)
class IndustryAuditCommand:
    history_root: Path
    required_sample_codes: int
    tushare_access_points: int


@dataclass(frozen=True)
class HoldoutCommand:
    parent_artifact_dir: Path
    evidence_dir: Path
    output_dir: Path | None


@dataclass(frozen=True)
class BaselineCommand:
    evidence_dir: Path
    diagnostics: Path | None
    dates: tuple[date, ...]


@dataclass(frozen=True)
class DailyStudyCommand:
    kind: Literal["qualification", "heat", "models", "factors"]
    evidence_dir: Path
    dates: tuple[date, ...] = ()
    evaluation_days: int = 60
    features: tuple[str, ...] = ()
    profiles: tuple[ScoringProfileId, ...] = ("v1", "v2", "v3", "v5")
    algorithms: tuple[str, ...] = ()
    fit: bool = False
    window: int | None = None
    folds: int = 1
    diagnostics: Path | None = None
    confirm_days: int = 0
    trials: tuple[str, ...] = ()


@dataclass(frozen=True)
class SelectionCommand:
    evidence_dir: Path


@dataclass(frozen=True)
class CompanyReplayCommand:
    evidence_dir: Path


ResearchEvidenceCommand = (
    BaselineCommand | CapabilityCommand | CompanyReplayCommand | QualificationCommand
    | IndustryAuditCommand | HoldoutCommand | SelectionCommand | DailyStudyCommand
)
