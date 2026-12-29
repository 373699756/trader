"""Training resource fixtures loaded from the sole production configuration."""

from dataclasses import replace
from functools import lru_cache
from pathlib import Path

from trader.training.application.resources import TrainingResourceSettings, TrainingSampleSettings
from trader.training.infra.resource_settings import LoadTrainingResourceSettings


@lru_cache(maxsize=1)
def TrainingResourceSettingsFixture() -> TrainingResourceSettings:
    return LoadTrainingResourceSettings(Path(__file__).resolve().parents[3], "hdd")


def TrainingSampleSettingsFixture(**changes: int) -> TrainingSampleSettings:
    return replace(TrainingResourceSettingsFixture().samples, **changes)
