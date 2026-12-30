"""Separate binary calibration from continuous and ordinal study objectives."""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import dataclass, replace
from typing import Literal, Protocol

import numpy as np
from threadpoolctl import threadpool_limits

from trader.recommendation.domain.publication.models import Strategy
from trader.training.domain.evaluation.return_study import ReturnCandidate
from trader.training.infra.research.linear_returns import LinearModels
from trader.training.infra.research.rank_returns import RankModels
from trader.training.infra.research.study_algorithms import (
    Check,
    Scores,
    StudyAlgorithmUnavailableError,
    StudyMatrix,
    ValidateStudySplits,
)
from trader.training.infra.research.study_calibration import CalibrateStudyScores, StudyCalibration
from trader.training.infra.research.study_fit import StudyFoldInputs
from trader.training.infra.research.study_scoring import StudyFittingSettings
from trader.training.infra.research.tree_returns import TreeModels


@dataclass(frozen=True, slots=True)
class ReturnScores:
    model: str
    factors: tuple[str, ...]
    scope: Literal["industry", "common_market", "market"]
    calibration: StudyCalibration
    order_values: Scores
    hit_rows: int
    return_rows: int
    grouping_issue: str | None = None

    def __post_init__(self) -> None:
        # Check both the initial regression and each alternative reusing the calibrated probabilities.
        if (
            self.order_values.shape != self.probabilities.shape or np.isinf(self.order_values).any()
            or not np.array_equal(np.isfinite(self.order_values), np.isfinite(self.probabilities))
        ):
            raise StudyAlgorithmUnavailableError("return_coverage_mismatch")
        self.order_values.flags.writeable = False
        self.probabilities.flags.writeable = False

    @property
    def probabilities(self) -> Scores:
        return self.calibration.probabilities

    @property
    def calibration_rows(self) -> int:
        return self.calibration.rows


class ReturnResult(Protocol):
    """Calibrate raw hit scores and preserve a separate, unrounded ordering vector."""

    def __call__(
        self, model: str, logits: Scores, values: Scores,
        scope: Literal["industry", "common_market", "market"] = "market",
        training: StudyMatrix = ...,
    ) -> ReturnScores: ...


def _base(part: StudyMatrix, candidate: ReturnCandidate) -> StudyMatrix:
    names = candidate.base_factors
    return replace(part, features=part.features[:, :len(names)], factor_names=names)


def _models(
    candidate: ReturnCandidate, inputs: StudyFoldInputs, settings: StudyFittingSettings, check: Check,
) -> Iterator[ReturnScores]:
    fitting, early, prediction = inputs.fitting, inputs.early, inputs.prediction
    strategy = candidate.target.strategy
    ValidateStudySplits(strategy, candidate.algorithm, fitting, early, prediction, check)
    boundary = len(inputs.calibration_labels)
    horizon = 5 if strategy is Strategy.D25 else 1
    if (
        not 0 < boundary < len(prediction.dates)
        or int(prediction.dates[boundary - 1]) + horizon >= prediction.dates[boundary]
    ):
        raise StudyAlgorithmUnavailableError("return_calibration_overlap")

    def result(
        model: str, logits: Scores, values: Scores,
        scope: Literal["industry", "common_market", "market"] = "market",
        training: StudyMatrix = fitting,
    ) -> ReturnScores:
        labels = inputs.calibration_labels
        if logits.shape != prediction.labels.shape or np.isinf(logits).any():
            raise StudyAlgorithmUnavailableError("return_logits_invalid")
        covered = np.isfinite(logits[:boundary]) & (labels >= 0)
        if len(np.unique(prediction.dates[:boundary][covered])) != settings.research.calibration_sessions:
            raise StudyAlgorithmUnavailableError("study_calibration_dates_incomplete")
        calibrated = CalibrateStudyScores(
            candidate.calibration, logits[:boundary][covered], labels[covered],
            logits[boundary:], check, settings.research,
        )
        return ReturnScores(
            model, fitting.factor_names, scope, calibrated, values,
            len(training.labels), int(np.isfinite(training.returns_pct).sum()),
        )

    if candidate.profile == "v1":
        yield from LinearModels(candidate, inputs, settings, check, result)
    elif candidate.profile == "v2":
        yield from TreeModels(candidate, inputs, settings, check, result)
    elif candidate.profile == "v3":
        yield from RankModels(candidate, inputs, settings, check, result)
    else:
        raise ValueError("return_daily_profile_invalid")


def FitReturnModels(
    candidate: ReturnCandidate, inputs: StudyFoldInputs, settings: StudyFittingSettings, check: Check,
) -> tuple[ReturnScores, ...]:
    """Compare only matched rows. The local ablation removes columns, never changes the roster."""
    if (
        any(column.flags.writeable for part in (inputs.fitting, inputs.early, inputs.prediction)
            for column in (part.features, part.labels, part.returns_pct, part.dates, part.industries, part.regimes))
        or inputs.calibration_labels.flags.writeable
        or inputs.fitting.factor_names != candidate.factors
        or inputs.calibration_labels.ndim != 1 or not np.isin(inputs.calibration_labels, (-1, 0, 1)).all()
        or np.any(inputs.prediction.labels != -1) or not np.isnan(inputs.prediction.returns_pct).all()
    ):
        raise ValueError("return_fold_not_blind")
    groups = (inputs,) if candidate.profile == "v1" else (
        replace(
            inputs, fitting=_base(inputs.fitting, candidate), early=_base(inputs.early, candidate),
            prediction=_base(inputs.prediction, candidate),
        ),
        inputs,
    )
    with threadpool_limits(limits=1, user_api="blas"):
        return tuple(result for group in groups for result in _models(candidate, group, settings, check))
