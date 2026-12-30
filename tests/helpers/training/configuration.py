"""Typed fitting overrides over the current training configuration."""

from __future__ import annotations

from dataclasses import replace
from functools import lru_cache
from pathlib import Path
from typing import TYPE_CHECKING, TypedDict

if TYPE_CHECKING:
    from typing_extensions import Unpack

from trader.training.domain.v1.learned_rank import V1TrainingSettings
from trader.training.infra.learned_rank_settings import LoadV1TrainingSettings
from trader.training.infra.tra.settings import TraComputeDtype, TraFittingParameters
from trader.training.infra.training_settings import LoadD25TrainingSettings

PROJECT_ROOT = Path(__file__).resolve().parents[3]


class _V1Changes(TypedDict, total=False):
    fit_dates: int
    calibration_gap_dates: int
    calibration_dates: int
    validation_dates: int
    embargo_dates: int
    minimum_training_rows: int
    l2_penalty: float


class _TraChanges(TypedDict, total=False):
    minimum_industry_training_rows: int
    learning_rate: float
    weight_decay: float
    dropout: float
    batch_size: int
    epochs: int
    seed: int
    hidden_channels: int
    compute_dtype: TraComputeDtype
    compute_threads: int
    experts: int
    temperature: float
    transport_weight: float
    transport_epsilon: float
    transport_iterations: int


@lru_cache(maxsize=1)
def _v1_settings() -> V1TrainingSettings:
    return LoadV1TrainingSettings(PROJECT_ROOT)


@lru_cache(maxsize=1)
def _tra_settings() -> TraFittingParameters:
    settings = LoadD25TrainingSettings(PROJECT_ROOT, "v5").fitting
    assert isinstance(settings, TraFittingParameters)
    return settings


def V1TrainingSettingsFixture(
    *, settings: V1TrainingSettings | None = None, **changes: Unpack[_V1Changes],
) -> V1TrainingSettings:
    return replace(settings if settings is not None else _v1_settings(), **changes)


def TraFittingParametersFixture(
    *, settings: TraFittingParameters | None = None, **changes: Unpack[_TraChanges],
) -> TraFittingParameters:
    return replace(settings if settings is not None else _tra_settings(), **changes)
