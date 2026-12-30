"""Training evidence for a single joint Tomorrow and D25 baseline."""

import re
from collections.abc import Collection
from dataclasses import dataclass
from datetime import date, timedelta
from math import isfinite

from trader.recommendation.domain.outcomes.prediction_target import PredictionTarget
from trader.recommendation.domain.publication.models import Strategy
from trader.recommendation.domain.scoring.profile_identity import SCORING_PROFILE_IDS, ScoringProfileId
from trader.recommendation.domain.scoring.profile_selection import DEFAULT_PROFILES
from trader.training.domain.model_quality import ModelQuality

_SHA256 = re.compile(r"[0-9a-f]{64}")


def BaselineProfiles(values: Collection[str]) -> tuple[ScoringProfileId, ...]:
    """Accept only complete joint runs and keep historical four-profile receipts readable."""
    for profiles in (DEFAULT_PROFILES, SCORING_PROFILE_IDS):
        if len(values) == len(profiles) and set(values) == set(profiles):
            return profiles
    raise ValueError("baseline_training_profiles_invalid")


@dataclass(frozen=True, slots=True)
class BaselineModel:
    """The calibration and Brier scores describe the evaluated model."""

    profile: ScoringProfileId
    strategy: Strategy
    target: PredictionTarget
    model_identity: str
    reused: bool
    quality: ModelQuality
    assessment_dates: tuple[date, ...]
    positive_rows: int
    labeled_rows: int | None
    diagnostic_model_identity: str

    def __post_init__(self) -> None:
        quality = self.quality
        if (
            self.profile not in SCORING_PROFILE_IDS or self.target.strategy is not self.strategy
            or not _SHA256.fullmatch(self.model_identity) or not _SHA256.fullmatch(self.diagnostic_model_identity)
            or (self.model_identity == self.diagnostic_model_identity) != (self.strategy is Strategy.D25)
            or type(self.reused) is not bool
            or (quality.diagnostic_calibration is not None) != (self.strategy is Strategy.TOMORROW)
        ):
            raise ValueError("baseline_training_model_identity_invalid")
        maturity = 5 if self.strategy is Strategy.D25 else 1
        if (
            not self.assessment_dates or self.assessment_dates != tuple(sorted(set(self.assessment_dates)))
            or quality.validation_start != self.assessment_dates[0] or quality.validation_end != self.assessment_dates[-1]
            or quality.label_cutoff != quality.validation_end
            or (quality.source_cutoff - self.assessment_dates[-1]).days < maturity
            or quality.trained_at.utcoffset() != timedelta(hours=8) or quality.trained_at.date() < quality.source_cutoff
        ):
            raise ValueError("baseline_training_dates_invalid")
        if (
            type(self.positive_rows) is not int
            or not 0 <= self.positive_rows <= quality.scored_rows
            or (self.labeled_rows is None) != (self.strategy is Strategy.TOMORROW)
            or self.labeled_rows is not None and (type(self.labeled_rows) is not int or self.labeled_rows < quality.scored_rows)
            or quality.coverage_complete and quality.scored_rows < len(self.assessment_dates)
            or any(
                (value is None) != (quality.scored_rows == 0)
                or value is not None and (isinstance(value, bool) or not 0 <= value <= 1)
                for value in (quality.brier, quality.baseline_brier)
            )
        ):
            raise ValueError("baseline_training_assessment_invalid")


@dataclass(frozen=True, slots=True)
class BaselineTraining:
    elapsed_seconds: float
    history_snapshot_hash: str
    industry_content_hash: str
    models: tuple[BaselineModel, ...]

    @property
    def profiles(self) -> tuple[ScoringProfileId, ...]:
        return BaselineProfiles({model.profile for model in self.models})

    def __post_init__(self) -> None:
        profiles = self.profiles
        expected = {(profile, strategy) for profile in profiles for strategy in (Strategy.TOMORROW, Strategy.D25)}
        production = {model.model_identity for model in self.models}
        diagnostics = {model.diagnostic_model_identity for model in self.models if model.strategy is Strategy.TOMORROW}
        if (
            isinstance(self.elapsed_seconds, bool) or not isfinite(self.elapsed_seconds) or self.elapsed_seconds <= 0
            or not _SHA256.fullmatch(self.history_snapshot_hash) or not _SHA256.fullmatch(self.industry_content_hash)
            or len(self.models) != len(expected) or {(model.profile, model.strategy) for model in self.models} != expected
            or len({model.quality.source_cutoff for model in self.models}) != 1
            or len(production) != len(expected) or len(diagnostics) != len(profiles)
            or not production.isdisjoint(diagnostics)
            or any(
                len({model.assessment_dates[-1] for model in self.models if model.strategy is strategy}) != 1
                for strategy in (Strategy.TOMORROW, Strategy.D25)
            )
        ):
            raise ValueError("baseline_training_joint_run_invalid")
