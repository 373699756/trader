"""Pure consumer contract for the frozen Tomorrow training input."""

from __future__ import annotations

import dataclasses
import re
from dataclasses import dataclass
from datetime import date
from typing import Literal

from trader.recommendation.domain.market.feature_contracts import TOMORROW_MODEL_FEATURE_MANIFEST
from trader.training.domain.daily_training_input import DailyInputFailures, FrozenDailyInputDescriptor
from trader.training.domain.evaluation.research_identity import CanonicalResearchHash

TomorrowTrainingInputCompatibilityStatus = Literal["compatible", "incompatible"]

_SHA256 = re.compile(r"^[0-9a-f]{64}$")
_REASON = re.compile(r"^[a-z0-9_]{1,96}$")
_RESEARCH_SESSIONS = 2000

TOMORROW_TRAINING_ALPHA_NAMES = TOMORROW_MODEL_FEATURE_MANIFEST.names
TOMORROW_TRAINING_ALPHA_UNITS = TOMORROW_MODEL_FEATURE_MANIFEST.units


@dataclass(frozen=True)
class TomorrowTrainingInputCompatibility:
    status: TomorrowTrainingInputCompatibilityStatus
    parent_manifest_hash: str
    input_manifest_hash: str
    input_descriptor_hash: str
    feature_names: tuple[str, ...]
    feature_units: tuple[str, ...]
    failure_reasons: tuple[str, ...]
    training_started: bool = False
    terminal_holdout_opened: bool = False
    production_authority: bool = False
    automatic_model_update: bool = False
    content_hash: str = dataclasses.field(init=False)

    def __post_init__(self) -> None:
        hashes = (self.parent_manifest_hash, self.input_manifest_hash, self.input_descriptor_hash)
        if any(_SHA256.fullmatch(value) is None for value in hashes):
            raise ValueError("Tomorrow training input compatibility parent identity is invalid")
        reasons = tuple(sorted(set(self.failure_reasons)))
        if any(_REASON.fullmatch(reason) is None for reason in reasons):
            raise ValueError("Tomorrow training input compatibility failure reason is invalid")
        expected_status = "compatible" if not reasons else "incompatible"
        if self.status != expected_status:
            raise ValueError("Tomorrow training input compatibility status is inconsistent")
        if self.feature_names != TOMORROW_TRAINING_ALPHA_NAMES or self.feature_units != TOMORROW_TRAINING_ALPHA_UNITS:
            raise ValueError("Tomorrow training input compatibility alpha contract is invalid")
        if (
            self.training_started
            or self.terminal_holdout_opened
            or self.production_authority
            or self.automatic_model_update
        ):
            raise ValueError(
                "Tomorrow training input compatibility cannot train, open holdout, or authorize production"
            )
        object.__setattr__(self, "failure_reasons", reasons)
        object.__setattr__(self, "content_hash", CanonicalResearchHash(self))


def EvaluateTomorrowTrainingInput(
    descriptor: FrozenDailyInputDescriptor,
    *,
    expected_manifest_hash: str,
    expected_source_cutoff: date,
) -> TomorrowTrainingInputCompatibility:
    """Attach the Tomorrow research feature manifest to the daily check."""

    reasons = DailyInputFailures(
        descriptor, expected_manifest_hash=expected_manifest_hash, expected_source_cutoff=expected_source_cutoff,
        expected_sessions=_RESEARCH_SESSIONS,
    )
    return TomorrowTrainingInputCompatibility(
        status="compatible" if not reasons else "incompatible",
        parent_manifest_hash=expected_manifest_hash,
        input_manifest_hash=descriptor.manifest_hash,
        input_descriptor_hash=descriptor.content_hash,
        feature_names=TOMORROW_TRAINING_ALPHA_NAMES,
        feature_units=TOMORROW_TRAINING_ALPHA_UNITS,
        failure_reasons=reasons,
    )


__all__ = [
    "TOMORROW_TRAINING_ALPHA_NAMES",
    "TOMORROW_TRAINING_ALPHA_UNITS",
    "TomorrowTrainingInputCompatibility",
    "TomorrowTrainingInputCompatibilityStatus",
    "EvaluateTomorrowTrainingInput",
]
