"""Whitelisted quality evidence for both model status and ranked-list responses."""

from collections.abc import Mapping
from dataclasses import asdict
from datetime import date

from trader.recommendation.domain.publication.model_overview import ModelOverviewRow


_CALIBRATION = (
    "method", "raw_slope", "intercept", "slope", "rows", "positive_rows", "mean_probability", "constant_scores",
)
_QUALITY = (
    "trained_at", "source_cutoff", "label_cutoff", "validation_start", "validation_end", "scored_rows",
    "brier", "baseline_brier", "coverage_complete", "hits", "seats", "unsettled",
)


def _scalars(raw: Mapping[object, object], fields: tuple[str, ...]) -> dict[str, object]:
    result: dict[str, object] = {}
    for key in fields:
        if key in raw:
            value = raw[key]
            if isinstance(value, date):
                result[key] = value.isoformat()
            elif value is None or type(value) in (str, float, int, bool):
                result[key] = value
    return result


def ProjectModelQuality(raw: object) -> dict[str, object] | None:
    if not isinstance(raw, Mapping):
        return None
    projected = _scalars(raw, _QUALITY)
    for key in ("calibration", "diagnostic_calibration"):
        calibration = raw.get(key)
        projected[key] = _scalars(calibration, _CALIBRATION) if isinstance(calibration, Mapping) else None
    return projected


def ProjectModelOverview(row: ModelOverviewRow) -> dict[str, object]:
    head = row.head
    loaded, attempt = head.loaded, head.latest_attempt
    reason = attempt.reason if attempt else None
    if reason and (len(reason) > 128 or not reason.isascii() or not reason.isidentifier()):
        reason = None
    return {
        "profile_id": head.profile_id, "strategy": head.strategy.value, "restart_required": head.restart_required,
        "loaded": {"model_hash": loaded.model_hash, "label_cutoff": loaded.label_cutoff.isoformat(),
                   "quality": ProjectModelQuality(asdict(loaded.quality)) if loaded.quality else None} if loaded else None,
        "latest_attempt": {
            "finished_at": attempt.finished_at.isoformat(), "status": attempt.status, "reason": reason,
            "source_cutoff": attempt.source_cutoff.isoformat() if attempt.source_cutoff else None,
        } if attempt else None,
        "local_history_cutoff": row.local_history_cutoff.isoformat() if row.local_history_cutoff else None,
        "expected_history_cutoff": row.expected_history_cutoff.isoformat() if row.expected_history_cutoff else None,
        "lag_sessions": row.lag_sessions,
        "training_expected_cutoff": row.training_expected_cutoff.isoformat() if row.training_expected_cutoff else None,
        "training_lag_sessions": row.training_lag_sessions,
    }
