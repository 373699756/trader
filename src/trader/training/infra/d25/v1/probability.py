"""D25 V1 market-wide L2 logistic regression on the matured D25 hit event."""

from collections.abc import Callable
from contextlib import ExitStack
from datetime import date, datetime
from pathlib import Path

import numpy as np

from trader.infra.clock.shanghai import InShanghaiTime
from trader.infra.clock.utc import UtcNow
from trader.recommendation.domain.market.v1.features import LEARNED_RANK_FEATURE_IDS
from trader.training.domain.v1.learned_rank import LearnedRankDateSplit, V1TrainingSettings
from trader.training.infra.d25.calibration import AssessD25Probabilities, CalibrateD25Outcomes, HasD25ProbabilityLabels
from trader.training.infra.d25.probability_model import D25ProbabilityBinding, D25ProbabilityModel
from trader.training.infra.d25.v1.model import FitD25Logistic
from trader.training.infra.d25.v1.samples import CheckV1Cancellation, LearnedRankMatrixRequest, LearnedRankSampleIndex


def FitV1D25Probability(
    samples: LearnedRankSampleIndex,
    directory: Path,
    split: LearnedRankDateSplit,
    settings: V1TrainingSettings,
    binding: D25ProbabilityBinding,
    *,
    cancel_requested: Callable[[], bool] | None,
    clock: Callable[[], datetime] = UtcNow,
) -> D25ProbabilityModel:
    with ExitStack() as resources:
        fit, calibration = samples.read_matrices(
            tuple(LearnedRankMatrixRequest(days) for days in (
                split.fitting, split.calibration,
            )), directory, resources, cancel_requested=cancel_requested,
        )
        if any(tuple(sorted(set(matrix.dates))) != dates for matrix, dates in (
            (fit, split.fitting), (calibration, split.calibration),
        )):
            raise ValueError("d25_probability_v1_dates_incomplete")
        if len(fit.targets) < settings.minimum_training_rows:
            raise ValueError("d25_probability_training_rows_insufficient")
        if not HasD25ProbabilityLabels(fit.targets):
            raise ValueError("d25_probability_v1_labels_insufficient")
        model, logits = FitD25Logistic(
            fit.features, fit.targets, settings.l2_penalty, lambda: CheckV1Cancellation(cancel_requested),
        )
        scores = logits(calibration.features)
        calibrated = CalibrateD25Outcomes(scores, calibration.targets, lambda: CheckV1Cancellation(cancel_requested))
        training_rows, training_positive = len(fit.targets), int(np.count_nonzero(fit.targets == 2))
    sample_rows, labeled_rows = samples.d25_validation_counts(split.validation)
    scores = np.empty((0, 3))
    labels = np.empty(0)
    scored_dates: set[date] = set()
    with ExitStack() as resources:
        if labeled_rows:
            validation, = samples.read_matrices(
                (LearnedRankMatrixRequest(split.validation),), directory, resources,
                cancel_requested=cancel_requested,
            )
            labels = validation.targets
            scores = np.empty((len(labels), 3))
            for start in range(0, len(labels), 4096):
                CheckV1Cancellation(cancel_requested)
                batch = slice(start, start + 4096)
                scores[batch] = logits(validation.features[batch])
            scored_dates.update(validation.dates)
        assessment = AssessD25Probabilities(
            scores, labels, calibrated, validation_dates=split.validation, scored_dates=scored_dates,
            sample_rows=sample_rows, labeled_rows=labeled_rows, training_rows=training_rows,
            training_positive_rows=training_positive,
        )
    return D25ProbabilityModel(
        "v1", binding, LEARNED_RANK_FEATURE_IDS,
        split.fitting, split.calibration, calibrated, (("", model),), assessment,
        InShanghaiTime(clock()),
    )
