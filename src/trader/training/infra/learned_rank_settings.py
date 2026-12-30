"""Parse the V1 Logistic training configuration at the I/O boundary."""

from collections.abc import Mapping
from pathlib import Path

from trader.infra.settings.parser import Integer, Number, ProfileMapping, RequireExactKeys
from trader.training.domain.training_dates import MAX_PRODUCTION_FIT_DATES
from trader.training.domain.v1.learned_rank import V1TrainingSettings
from trader.training.infra.resource_settings import ReadTrainingConfiguration


def LoadV1TrainingSettings(project_root: Path) -> V1TrainingSettings:
    document = ReadTrainingConfiguration(project_root / "config" / "training.json")
    values = ProfileMapping(document.get("profiles"), "v1", "training.profiles")
    return ParseV1TrainingSettings(values)


def ParseV1TrainingSettings(values: Mapping[str, object]) -> V1TrainingSettings:
    """Parse the same strict settings in config and the artifact manifest."""
    integer_fields = (
        "fit_dates",
        "calibration_gap_dates",
        "calibration_dates",
        "validation_dates",
        "embargo_dates",
        "minimum_training_rows",
    )
    RequireExactKeys(
        values, {*integer_fields, "l2_penalty"}, "training.v1"
    )
    return V1TrainingSettings(
        fit_dates=Integer(values, "fit_dates", minimum=1, maximum=MAX_PRODUCTION_FIT_DATES),
        calibration_gap_dates=Integer(values, "calibration_gap_dates", minimum=1),
        calibration_dates=Integer(values, "calibration_dates", minimum=1),
        validation_dates=Integer(values, "validation_dates", minimum=1),
        embargo_dates=Integer(values, "embargo_dates", minimum=5),
        minimum_training_rows=Integer(values, "minimum_training_rows", minimum=1),
        l2_penalty=Number(values, "l2_penalty", minimum=0.000001),
    )


__all__ = ["LoadV1TrainingSettings", "ParseV1TrainingSettings"]
