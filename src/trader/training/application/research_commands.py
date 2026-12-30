"""Immutable offline research commands passed to the composition root."""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import date
from pathlib import Path
from typing import TYPE_CHECKING, Literal, TypeAlias

from trader.recommendation.domain.publication.models import Strategy
from trader.recommendation.domain.scoring.profile_identity import SCORING_PROFILE_IDS
from trader.training.domain.evaluation.study_inputs import MAX_STUDY_EVALUATION_SESSIONS

if TYPE_CHECKING:
    from trader.recommendation.domain.scoring.profile_identity import ScoringProfileId
    from trader.training.application.capability_completion import CapabilityExecution
    from trader.training.application.company_replay import CompanyCaptureReport, CompanyReplayReport, SettlementAudit
    from trader.training.application.cross_strategy_conclusion import CrossStrategyConclusion
    from trader.training.application.daily_predictions import DailyPredictionReport
    from trader.training.application.daily_study import DailyStudyReport
    from trader.training.application.research_baseline import ResearchBaseline
    from trader.training.application.return_evaluation import ReturnEvaluation
    from trader.training.application.selection_execution import SelectionResearchExecution
    from trader.training.application.terminal_holdout_execution import TerminalPreflightReport
    from trader.training.domain.evaluation.historical_industry_facts import HistoricalIndustryDatasetReport
    from trader.training.domain.evaluation.point_in_time_data_qualification import PointInTimeDataQualificationReport

    ResearchEvidenceResult: TypeAlias = (
        CapabilityExecution
        | CompanyCaptureReport
        | DailyPredictionReport
        | CompanyReplayReport
        | SettlementAudit
        | CrossStrategyConclusion
        | HistoricalIndustryDatasetReport
        | PointInTimeDataQualificationReport
        | ResearchBaseline
        | ReturnEvaluation
        | DailyStudyReport
        | SelectionResearchExecution
        | TerminalPreflightReport
    )


@dataclass(frozen=True)
class CapabilityCommand:
    runtime_dir: Path
    output_dir: Path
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
    parent_dir: Path
    evidence_dir: Path
    output_dir: Path | None
    data_root: Path

    @property
    def openings(self) -> Path:
        return self.data_root / "research" / "terminal_holdout"

    def __post_init__(self) -> None:
        root = self.openings
        for directory in (self.parent_dir, self.evidence_dir, self.output_dir):
            if directory is not None and (directory == root or root in directory.parents or directory in root.parents):
                raise ValueError("terminal_opening_directory_overlap")


@dataclass(frozen=True)
class BaselineCommand:
    evidence_dir: Path
    diagnostics: Path | None
    dates: tuple[date, ...]


@dataclass(frozen=True)
class ReturnStudyCommand:
    evidence_dir: Path
    profile: ScoringProfileId
    strategy: Strategy
    evaluation_days: int | None
    fit: bool

    def __post_init__(self) -> None:
        if (
            self.profile not in SCORING_PROFILE_IDS or self.strategy not in (Strategy.TOMORROW, Strategy.D25)
            or self.evaluation_days is not None and (
                type(self.evaluation_days) is not int or not 1 <= self.evaluation_days <= MAX_STUDY_EVALUATION_SESSIONS
            )
        ):
            raise ValueError("return_study_options_invalid")


@dataclass(frozen=True)
class DailyStudyCommand:
    kind: Literal["qualification", "heat", "models", "factors"]
    evidence_dir: Path
    dates: tuple[date, ...] = ()
    evaluation_days: int | None = None
    features: tuple[str, ...] = ()
    profiles: tuple[ScoringProfileId, ...] = SCORING_PROFILE_IDS
    algorithms: tuple[str, ...] = ()
    fit: bool = False
    window: int | None = None
    folds: int = 1
    diagnostics: Path | None = None
    confirm_days: int = 0
    trials: tuple[str, ...] = ()
    require_regimes: bool = False

    def __post_init__(self) -> None:
        if self.require_regimes and (self.kind != "models" or not self.fit or not self.confirm_days):
            raise ValueError("study_regime_gate_requires_confirmation")


@dataclass(frozen=True)
class SelectionCommand:
    evidence_dir: Path


@dataclass(frozen=True)
class DailyPredictionCommand:
    data_root: Path
    candidate: Path
    history_root: Path
    output_dir: Path


@dataclass(frozen=True)
class CompanyCaptureCommand:
    """Prepare a separate candidate projection before the day's scoring cut."""

    data_root: Path
    candidate: Path
    output_dir: Path


@dataclass(frozen=True)
class CompanyReplayCommand:
    evidence_dir: Path
    audit_dates: tuple[date, ...] = ()
    audit_population: tuple[ScoringProfileId, Strategy] | None = None
    fallback_adoption_sha256: str | None = None
    prepare_outcomes: str | None = None
    settlement_dates: tuple[date, ...] = ()
    prepare_plan: tuple[ScoringProfileId, Strategy] | None = None
    signals: tuple[tuple[date, str], ...] = ()
    evaluate_outcomes: tuple[str, str] | None = None
    lock_predictions: bool = False
    check_predictions: str | None = None

    def __post_init__(self) -> None:
        if sum((
            bool(self.audit_dates), bool(self.settlement_dates), self.prepare_plan is not None,
            self.prepare_outcomes is not None, self.evaluate_outcomes is not None,
        )) > 1:
            raise ValueError("company replay modes cannot be combined")
        if (self.prepare_plan is not None) != bool(self.signals) or (
            self.prepare_plan is not None and (
                self.prepare_plan[0] not in SCORING_PROFILE_IDS or self.prepare_plan[1] not in (Strategy.TOMORROW, Strategy.D25)
            )
        ):
            raise ValueError("plan preparation requires a scored strategy and dated adoption receipts")
        if any(not re.fullmatch(r"[0-9a-f]{64}", pin) for _, pin in self.signals):
            raise ValueError("invalid candidate adoption digest")
        if self.evaluate_outcomes is not None and (
            len(self.evaluate_outcomes) != 2
            or any(not isinstance(pin, str) or not re.fullmatch(r"[0-9a-f]{64}", pin) for pin in self.evaluate_outcomes)
        ):
            raise ValueError("evaluation requires a blind digest and a settlement digest")
        if self.prepare_outcomes is not None and (
            self.audit_dates or not re.fullmatch(r"[0-9a-f]{64}", self.prepare_outcomes)
        ):
            raise ValueError("settlement preparation requires a blind digest and cannot audit dates")
        for dates in (self.audit_dates, self.settlement_dates, tuple(day for day, _ in self.signals)):
            if len(dates) > 366 or tuple(sorted(set(dates))) != dates:
                raise ValueError("company replay requires up to 366 strictly ascending dates")
        if self.fallback_adoption_sha256 is not None and (
            len(self.audit_dates) != 1 or not re.fullmatch(r"[0-9a-f]{64}", self.fallback_adoption_sha256)
        ):
            raise ValueError("fallback verification requires one audit date and the candidate adoption digest")
        if self.prediction_diagnostic and self.fallback_adoption_sha256 is None:
            raise ValueError("prediction diagnostics require the original fallback verification")
        if self.check_predictions is not None and (
            self.lock_predictions or self.audit_population is None or not re.fullmatch(r"[0-9a-f]{64}", self.check_predictions)
        ):
            raise ValueError("checking predictions requires a single profile and strategy and the earlier lock digest")
        if self.audit_population is not None and (
            len(self.audit_dates) != 1 or self.audit_population[0] not in SCORING_PROFILE_IDS
            or self.audit_population[1] not in (Strategy.TOMORROW, Strategy.D25)
        ):
            raise ValueError("population details require one date, one profile and one scored strategy")

    @property
    def prediction_diagnostic(self) -> bool:
        return self.lock_predictions or self.check_predictions is not None


ResearchEvidenceCommand = (
    BaselineCommand | CapabilityCommand | CompanyCaptureCommand | CompanyReplayCommand | QualificationCommand
    | IndustryAuditCommand | HoldoutCommand | SelectionCommand | DailyStudyCommand | DailyPredictionCommand
    | ReturnStudyCommand
)
