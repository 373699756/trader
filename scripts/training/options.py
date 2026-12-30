"""Immutable inputs owned by the training diagnostic adapter."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from pathlib import Path
from typing import Literal

from scripts.core.paths import PROJECT_ROOT
from scripts.training.resources.execution_selection import (
    ComputationCandidate,
    CpuCandidate,
    ExecutionCandidate,
    ExecutionComponent,
    FanoutCandidate,
    ParseExecutionComponents,
)
from trader.recommendation.domain.scoring.profile_identity import ScoringProfileId
from trader.recommendation.domain.scoring.profile_selection import DEFAULT_PROFILES, ParseTrainingProfiles


@dataclass(frozen=True)
class TrainingOptions:
    action_identity: str
    command_timeout_seconds: float = 180.0
    runtime_config: Path = PROJECT_ROOT / 'config/runtime.json'
    history_root: Path | None = None
    v5_probe_directory: Path | None = None
    v5_kernel_probe: bool = False
    v5_window_comparison: bool = False
    training_probe_directory: Path | None = None
    wide_sample_source: Path | None = None
    baseline_checkout: Path | None = None
    v5_sample_root: Path | None = None
    v5_candidate_config: Path | None = None
    training_profiles: tuple[ScoringProfileId, ...] = DEFAULT_PROFILES
    training_signal_date: date | None = None
    product_checkout: Path | None = None
    published_history_read_only: bool = False
    sample_cache_transfer: Literal["copy", "hardlink"] = "copy"
    scheduling_candidate: Literal["baseline", "fixed", "long_task_first", "borrowing"] = "baseline"
    scheduling_evidence: Path | None = None
    computation_candidate: ComputationCandidate = "baseline"
    execution_candidate: ExecutionCandidate = "baseline"
    cpu_candidate: CpuCandidate = "baseline"
    training_benchmark_rounds: int = 1
    reference_config: Path | None = None
    quality_only: bool = False
    largest_only: bool = False
    cancel_after_batches: int | None = None
    prepare_samples: bool = False
    prepare_only: bool = False
    training_sample_size: int = 64
    training_sample_sessions: int = 750
    execution_components: tuple[ExecutionComponent, ...] = ()
    fanout_candidate: FanoutCandidate = "baseline"

    def __post_init__(self) -> None:
        if self.action_identity in {"training-alignment", "training-performance"}:
            ParseTrainingProfiles(",".join(self.training_profiles))
        if self.action_identity == "v5-training" and (not self.v5_kernel_probe or self.v5_window_comparison):
            ParseTrainingProfiles("v5")
        if self.action_identity == "v5-lite" and (
            self.quality_only or self.largest_only or self.v5_sample_root is not None and not self.prepare_only
        ):
            ParseTrainingProfiles("v5")
        if not isinstance(self.execution_components, tuple) or any(
            not isinstance(component, str) for component in self.execution_components
        ):
            raise ValueError("training_execution_components_invalid")
        if self.execution_candidate == "selected":
            if not self.execution_components:
                raise ValueError("training_execution_components_required_for_selected")
            if self.execution_components != ParseExecutionComponents(",".join(self.execution_components)):
                raise ValueError("training_execution_components_not_canonical")
        elif self.execution_components:
            raise ValueError("training_execution_components_require_selected")
