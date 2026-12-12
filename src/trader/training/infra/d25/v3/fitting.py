"""Fit one D25 event ranker over complete trading days across industries."""

from __future__ import annotations

from collections.abc import Callable
from datetime import datetime
from typing import TYPE_CHECKING

import numpy as np

from trader.infra.clock.shanghai import InShanghaiTime
from trader.recommendation.domain.publication.models import Strategy
from trader.training.application.training_progress import TrainingProgress
from trader.training.infra.d25.artifact import D25ProbabilityArtifact
from trader.training.infra.d25.calibration import (
    AssessD25Probabilities, CalibrateD25Probability, HasD25ProbabilityLabels, ReportD25Calibration,
)
from trader.training.infra.d25.tree import D25TreeModel
from trader.training.infra.fitting_settings import RidgeFittingParameters
from trader.training.infra.ranking import DailyBinaryRankRows, FitDailyBinaryRanker
from trader.training.infra.sample_index import SQLiteTrainingSampleIndex

if TYPE_CHECKING:
    from trader.training.infra.d25.training import D25EventFitRequest


def FitV3D25Probability(
    samples: SQLiteTrainingSampleIndex,
    request: D25EventFitRequest,
    check: Callable[[], None],
    *,
    progress: Callable[[TrainingProgress], None] | None,
    clock: Callable[[], datetime],
) -> D25ProbabilityArtifact:
    parameters = request.parameters
    if not isinstance(parameters, RidgeFittingParameters) or parameters.event_ranker is None:
        raise ValueError("d25_v3_event_ranker_parameters_missing")
    split = request.split
    contract = request.contract
    samples.require_split(split)

    def cancelled() -> bool:
        check()
        return False

    check()
    if progress is not None:
        progress(TrainingProgress("event_model_fit", "started", 0, 1, strategy=Strategy.D25))
    with (
        samples.d25_market_data(contract, "training", split.fitting_dates, check) as (fit, groups),
        samples.d25_market_data(contract, "early_stopping", split.early_stopping_dates, check) as (early, early_groups),
    ):
        if not HasD25ProbabilityLabels(fit.labels):
            raise ValueError("d25_probability_ranker_labels_insufficient")
        tree = FitDailyBinaryRanker(
            DailyBinaryRankRows(fit.features, fit.labels, groups),
            DailyBinaryRankRows(early.features, early.labels, early_groups),
            parameters.event_ranker,
            compute_threads=request.compute_threads,
            cancel_requested=cancelled,
        )
        training_rows = len(fit.labels)
        training_positive_rows = int(fit.labels.sum())
    if progress is not None:
        progress(TrainingProgress("event_model_fit", "completed", 1, 1, strategy=Strategy.D25))

    def predict(features: np.ndarray) -> np.ndarray:
        scores = np.empty(len(features))
        for start in range(0, len(features), 4096):
            check()
            batch = slice(start, start + 4096)
            scores[batch] = tree.predict(features[batch], raw_score=True, num_threads=request.compute_threads)
        return scores

    # Only stocks with an independent industry utility model can reach the scoring stage.
    industries = frozenset(request.industries)
    with ReportD25Calibration(progress), samples.d25_market_data(
        contract, "calibration", split.calibration_dates, check, industries=industries,
    ) as (calibration, _):
        calibrated = CalibrateD25Probability("v3", predict(calibration.features), calibration.labels, check)
    sample_rows, labeled_rows = samples.d25_validation_counts()
    with samples.d25_market_data(
        contract, "validation", split.validation_dates, check, industries=industries,
    ) as (validation, counts):
        assessment = AssessD25Probabilities(
            predict(validation.features), validation.labels, calibrated.weights,
            validation_dates=split.validation_dates,
            scored_dates={day for day, count in zip(split.validation_dates, counts, strict=True) if count},
            sample_rows=sample_rows, labeled_rows=labeled_rows, training_rows=training_rows,
            training_positive_rows=training_positive_rows,
        )
    return D25ProbabilityArtifact(
        "v3", request.binding, contract.feature_manifest.names,
        (*split.fitting_dates, *split.early_stopping_dates), split.calibration_dates,
        calibrated, (("", D25TreeModel(tree.model_to_string())),), assessment, InShanghaiTime(clock()),
    )
