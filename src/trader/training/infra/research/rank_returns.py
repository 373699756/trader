"""Pair V3 daily graded ranking with direct return regression on the same observations."""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import replace
from typing import TYPE_CHECKING

import numpy as np

from trader.training.domain.evaluation.return_study import ReturnCandidate
from trader.training.infra.research.study_algorithms import Check, StudyReturnRows
from trader.training.infra.research.study_fit import StudyFoldInputs
from trader.training.infra.research.study_scoring import StudyFittingSettings
from trader.training.infra.research.study_trees import RankScores, RegressionScores

if TYPE_CHECKING:
    from trader.training.infra.research.return_models import ReturnResult, ReturnScores


def RankModels(
    candidate: ReturnCandidate,
    inputs: StudyFoldInputs,
    settings: StudyFittingSettings,
    check: Check,
    result: ReturnResult,
) -> Iterator[ReturnScores]:
    """Calibrate one hit model independently of both single-stage ordering models."""
    check()
    strategy = candidate.target.strategy
    prediction = inputs.prediction.features
    evaluation = prediction[len(inputs.calibration_labels) :]
    # Reject a lost day before either comparison can be emitted. Suspended misses
    # remain in the binary daily groups, including those used for early stopping.
    settled = StudyReturnRows(inputs.fitting)
    early = StudyReturnRows(inputs.early)
    logits = RankScores(
        "lambdarank",
        inputs.fitting,
        inputs.early,
        prediction,
        check,
        tree=settings.v3,
        edges=(),
    )
    check()
    direct = RegressionScores(
        settled,
        settled.returns_pct.astype(np.float64, copy=False),
        evaluation,
        check,
        tree=settings.v3,
        early=early,
    )
    regression = result("direct", logits, direct)
    yield regression
    check()
    ranking = RankScores(
        "lambdarank_graded",
        settled,
        early,
        evaluation,
        check,
        tree=settings.v3,
        edges=settings.rank_edges(strategy),
    )
    yield replace(regression, model="lambdarank_graded", order_values=ranking)
