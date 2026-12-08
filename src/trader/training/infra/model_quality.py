"""Read the immutable model evidence stored with a recommendation snapshot."""

from datetime import date, datetime

from trader.training.domain.model_quality import ModelQuality
from trader.training.infra.probability_calibration import DecodeProbabilityCalibration


def DecodeModelQuality(value: object) -> ModelQuality:
    if not isinstance(value, dict) or set(value) != {
        "trained_at", "source_cutoff", "label_cutoff", "calibration", "validation_start", "validation_end",
        "scored_rows", "brier", "baseline_brier", "coverage_complete", "hits", "seats", "unsettled",
        "diagnostic_calibration",
    }:
        raise ValueError("invalid_probability_model_quality")
    try:
        return ModelQuality(
            datetime.fromisoformat(value["trained_at"]), date.fromisoformat(value["source_cutoff"]),
            date.fromisoformat(value["label_cutoff"]), DecodeProbabilityCalibration(value["calibration"]),
            date.fromisoformat(value["validation_start"]), date.fromisoformat(value["validation_end"]),
            value["scored_rows"], value["brier"], value["baseline_brier"], value["coverage_complete"],
            DecodeProbabilityCalibration(value["diagnostic_calibration"]) if value["diagnostic_calibration"] is not None else None,
            value["hits"], value["seats"], value["unsettled"],
        )
    except (TypeError, OverflowError) as exc:
        raise ValueError("invalid_probability_model_quality") from exc
