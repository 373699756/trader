"""Immutable offline research commands passed to the composition root."""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import date
from math import isfinite
from pathlib import Path
from typing import TYPE_CHECKING, Literal, TypeAlias

from trader.recommendation.domain.publication.models import Strategy
from trader.recommendation.domain.scoring.profile_identity import SCORING_PROFILE_IDS

if TYPE_CHECKING:
    from trader.recommendation.domain.scoring.profile_identity import ScoringProfileId
    from trader.training.application.capability_completion import CapabilityExecution
    from trader.training.application.company_replay import CompanyCaptureReport, CompanyReplayReport, SettlementAudit
    from trader.training.application.cross_strategy_conclusion import CrossStrategyConclusion
    from trader.training.application.daily_predictions import DailyPredictionReport
    from trader.training.application.daily_study import DailyStudyReport
    from trader.training.application.research_baseline import ResearchBaseline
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


def _valid_pins(encoder: str, probe: str) -> bool:
    return all(isinstance(pin, str) and re.fullmatch(r"[0-9a-f]{64}", pin) for pin in (encoder, probe))


@dataclass(frozen=True)
class KronosRequest:
    encoder: Path
    encoder_sha256: str
    cutoff: date
    probe: Path
    probe_sha256: str

    def __post_init__(self) -> None:
        if (
            not self.encoder.is_absolute() or not self.probe.is_absolute() or self.encoder == self.probe
            or not _valid_pins(self.encoder_sha256, self.probe_sha256)
            or type(self.cutoff) is not date
        ):
            raise ValueError("kronos_request_invalid")


@dataclass(frozen=True)
class KronosEvidence:
    """Independent pins and verified measurements for one CPU batch."""

    encoder_sha256: str
    cutoff: date
    probe_sha256: str
    cpu_seconds: float
    peak_rss_bytes: int
    disk_bytes: int

    def __post_init__(self) -> None:
        if (
            not _valid_pins(self.encoder_sha256, self.probe_sha256) or type(self.cutoff) is not date
            or type(self.cpu_seconds) not in (int, float) or not isfinite(self.cpu_seconds) or self.cpu_seconds <= 0
            or type(self.peak_rss_bytes) is not int or self.peak_rss_bytes <= 0
            or type(self.disk_bytes) is not int or not 0 < self.disk_bytes <= 128 * 1024**2
        ):
            raise ValueError("kronos_resources_unverified")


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
    kronos: KronosRequest | None = None
    require_regimes: bool = False

    def __post_init__(self) -> None:
        if self.require_regimes and (self.kind != "models" or not self.fit or not self.confirm_days):
            raise ValueError("study_regime_gate_requires_confirmation")
        requested = (
            self.kind == "models" and self.fit is True and "v5" in self.profiles
            and "kronos_mini" in (self.trials or self.algorithms) and not (self.trials and self.algorithms)
        )
        if requested != (self.kronos is not None):
            raise ValueError("kronos_request_mismatch")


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
        if self.evaluate_outcomes is not None and not _valid_pins(*self.evaluate_outcomes):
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
)
