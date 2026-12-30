"""Matched V2 grouping trials and industry-free LightGBM return objectives."""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import replace
from typing import TYPE_CHECKING, Literal

import numpy as np
from numpy.typing import NDArray

from trader.recommendation.domain.publication.models import Strategy
from trader.training.domain.evaluation.return_study import ReturnCandidate
from trader.training.infra.research.study_algorithms import (
    Check,
    Scores,
    StudyAlgorithmUnavailableError,
    StudyIndustryGroups,
    StudyMatrix,
    StudyReturnRows,
)
from trader.training.infra.research.study_fit import StudyFoldInputs
from trader.training.infra.research.study_scoring import StudyFittingSettings
from trader.training.infra.research.study_trees import RegressionScores, TreeScores

if TYPE_CHECKING:
    from trader.training.infra.research.return_models import ReturnResult, ReturnScores


def _subset(part: StudyMatrix, rows: NDArray[np.bool_]) -> StudyMatrix:
    return StudyMatrix(
        part.features[rows],
        part.labels[rows],
        part.returns_pct[rows],
        part.dates[rows],
        part.industries[rows],
        part.regimes[rows],
        part.factor_names,
    )


def _grouping_trials(
    inputs: StudyFoldInputs,
    settled: StudyMatrix,
    settings: StudyFittingSettings,
    check: Check,
    result: ReturnResult,
) -> tuple[ReturnScores, ReturnScores] | str:
    minimum = settings.v2.minimum_industry_training_rows
    if minimum is None:
        raise StudyAlgorithmUnavailableError("study_industry_threshold_missing")
    # Require enough observed returns before selecting the same sectors for both objectives.
    keys = tuple(key for key, _ in StudyIndustryGroups(settled, minimum, check, None))
    if not keys:
        return "study_no_eligible_industries"
    fitting, prediction = inputs.fitting, inputs.prediction
    shared = _subset(fitting, np.isin(fitting.industries, keys))
    if not np.array_equal(np.unique(shared.dates), np.unique(fitting.dates)):
        return "study_fitting_dates_incomplete"
    boundary = len(inputs.calibration_labels)
    evaluation = prediction.features[boundary:]

    def trial(scope: Literal["industry", "common_market"]) -> ReturnScores:
        logits = np.full(len(prediction.features), np.nan)
        direct = np.full(len(evaluation), np.nan)
        # Industry is a routing key only. Never append it as a feature to the pooled model.
        for key in keys if scope == "industry" else (None,):
            check()
            if key is None:
                part = shared
                focus = np.isin(prediction.industries, keys)
            else:
                part = _subset(shared, shared.industries == key)
                focus = prediction.industries == key
            observed = StudyReturnRows(part)
            logits[focus] = TreeScores(
                "lightgbm",
                part,
                prediction.features[focus],
                check,
                tree=settings.v2,
            )
            selected = focus[boundary:]
            direct[selected] = RegressionScores(
                observed,
                observed.returns_pct.astype(np.float64, copy=False),
                evaluation[selected],
                check,
                tree=settings.v2,
            )
        return result(
            "direct",
            logits,
            direct,
            scope,
            shared,
        )

    # Return both comparisons together. Keep calibration's coverage checks in the shared fitter.
    try:
        return trial("industry"), trial("common_market")
    except StudyAlgorithmUnavailableError as exc:
        if str(exc) in {
            "study_required_date_without_model_rows",
            "study_calibration_dates_incomplete",
            "study_calibration_rows_insufficient",
            "study_calibration_single_class",
            "study_evaluation_uncovered",
        }:
            return str(exc)
        raise


def TreeModels(
    candidate: ReturnCandidate,
    inputs: StudyFoldInputs,
    settings: StudyFittingSettings,
    check: Check,
    result: ReturnResult,
) -> Iterator[ReturnScores]:
    """Compare D25 grouping first, then vary only the industry-free regression objective."""
    check()
    fitting, prediction = inputs.fitting, inputs.prediction
    settled = StudyReturnRows(fitting)
    grouping_issue = None
    if candidate.target.strategy is Strategy.D25:
        comparison = _grouping_trials(inputs, settled, settings, check, result)
        if isinstance(comparison, str):
            grouping_issue = comparison
        else:
            yield from comparison

    check()
    logits = TreeScores(
        "lightgbm",
        fitting,
        prediction.features,
        check,
        tree=settings.v2,
    )
    evaluation = prediction.features[len(inputs.calibration_labels) :]
    y = settled.returns_pct.astype(np.float64, copy=False)

    def regress(target: Scores) -> Scores:
        check()
        return RegressionScores(
            settled,
            target,
            evaluation,
            check,
            tree=settings.v2,
        )

    market = replace(result("direct", logits, regress(y)), grouping_issue=grouping_issue)
    yield market
    positive = regress(np.maximum(y, 0))
    negative = regress(np.maximum(-y, 0))
    yield replace(market, model="split", order_values=positive - negative)
