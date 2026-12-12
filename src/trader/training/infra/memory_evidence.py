"""Typed memory evidence for D25 training on repacked history."""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import get_args

from trader.infra.serialization.fields import IsSha256Text
from trader.training.application.training_progress import TrainingStage

_TRAINING_STAGES: frozenset[str] = frozenset(get_args(TrainingStage))


@dataclass(frozen=True)
class D25TrainingStageDuration:
    stage: TrainingStage
    duration_ms: float

    def __post_init__(self) -> None:
        if self.stage not in _TRAINING_STAGES or not math.isfinite(self.duration_ms) or self.duration_ms < 0.0:
            raise ValueError("D25 training stage duration is invalid")


@dataclass(frozen=True)
class D25TrainingMemoryEvidence:
    training_status: str
    repeat_training_status: str
    training_input_hash: str
    model_hash: str
    report_hash: str
    peak_rss_bytes: int
    max_rss_bytes: int
    sample_database_peak_bytes: int
    stage_durations: tuple[D25TrainingStageDuration, ...]

    def __post_init__(self) -> None:
        if (
            self.training_status != "engineering_ready"
            or self.repeat_training_status != "engineering_ready"
            or any(not IsSha256Text(value) for value in (self.training_input_hash, self.model_hash, self.report_hash))
            or self.peak_rss_bytes < 1
            or self.max_rss_bytes < 1
            or self.peak_rss_bytes > self.max_rss_bytes
            or self.max_rss_bytes > 2048 * 1024 * 1024
            or self.sample_database_peak_bytes < 1
            or len({item.stage for item in self.stage_durations}) != len(self.stage_durations)
        ):
            raise ValueError("D25 training memory evidence is invalid")


__all__ = ["D25TrainingMemoryEvidence", "D25TrainingStageDuration"]
