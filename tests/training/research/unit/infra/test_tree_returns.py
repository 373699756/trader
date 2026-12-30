"""Synthetic V2 return supervision, industry admission and matched sample checks."""

from dataclasses import replace
from unittest.mock import Mock

import numpy as np
import pytest

from tests.training.study_settings import StudySettingsFixture
from trader.recommendation.domain.outcomes.prediction_target import PredictionTarget
from trader.recommendation.domain.publication.models import Strategy
from trader.training.domain.evaluation.return_study import ReturnCandidate
from trader.training.domain.evaluation.study_local import LOCAL_FACTORS
from trader.training.infra.research import tree_returns
from trader.training.infra.research.return_models import FitReturnModels
from trader.training.infra.research.study_algorithms import StudyAlgorithmUnavailableError
from trader.training.infra.research.study_fit import AllocateStudyMatrix, StudyFoldInputs
from trader.training.infra.research.study_scoring import StudyFittingSettings


def _settings() -> StudyFittingSettings:
    settings = StudySettingsFixture()
    return replace(
        settings,
        research=replace(settings.research, calibration_sessions=1),
        v2=replace(settings.v2, minimum_industry_training_rows=3, minimum_leaf_rows=1, boosting_rounds=3),
    )


def _fold(
    strategy: Strategy, industries: tuple[int, ...], returns: tuple[float, ...], universe: tuple[int, ...],
) -> tuple[ReturnCandidate, StudyFoldInputs]:
    target = PredictionTarget(strategy, 100 if strategy is Strategy.D25 else 500)
    candidate = ReturnCandidate(
        "v2",
        target,
        "daily_return",
        1,
        ("return_1d", "return_3d", *LOCAL_FACTORS),
    )
    fit_end = len(industries)
    early_end = fit_end + 2
    boundary = early_end + len(universe)
    size = boundary + len(universe)
    matrix = AllocateStudyMatrix(size, candidate)
    matrix.features[:] = np.arange(size * candidate.width).reshape(size, candidate.width)
    matrix.industries[:fit_end] = industries
    matrix.returns_pct[:fit_end] = returns
    matrix.labels[:fit_end] = np.asarray(returns) >= target.threshold_bps / 100
    matrix.dates[fit_end:early_end] = 6
    matrix.labels[fit_end:early_end] = (0, 1)
    matrix.returns_pct[fit_end:early_end] = (-1, 5)
    matrix.dates[early_end:boundary] = 12
    matrix.labels[early_end:boundary] = np.arange(len(universe)) % 2
    matrix.dates[boundary:] = 18
    matrix.industries[early_end:] = universe * 2
    inputs = StudyFoldInputs.from_matrix(
        matrix,
        fit_end,
        early_end,
        boundary,
        size,
        (),
        (),
        weights=None,
        history_seconds=0.0,
        feature_seconds=0.0,
        cpu_start=0.0,
    )
    inputs.freeze()
    return candidate, inputs


def test_tomorrow_split_excludes_suspended_returns_but_keeps_the_binary_miss(monkeypatch: pytest.MonkeyPatch) -> None:
    candidate, inputs = _fold(Strategy.TOMORROW, (0, 0, 0, 0), (-2, 0, 5, np.nan), (0, -1))
    binary = Mock(wraps=tree_returns.TreeScores)
    regress = Mock(side_effect=[np.array(pair) for pair in ((2.0, 3.0), (1.0, 4.0), (3.0, 0.5)) * 2])
    monkeypatch.setattr(tree_returns, "TreeScores", binary)
    monkeypatch.setattr(tree_returns, "RegressionScores", regress)
    scores = FitReturnModels(candidate, inputs, _settings(), lambda: None)
    assert len(scores) == 4 and binary.call_count == 2
    for index, (direct, split) in enumerate(zip(scores[::2], scores[1::2], strict=True)):
        assert direct.scope == split.scope == "market"
        assert (direct.model, split.model) == ("direct", "split")
        assert (direct.hit_rows, direct.return_rows) == (4, 3)
        np.testing.assert_array_equal(binary.call_args_list[index].args[1].labels, [0, 0, 1, 0])
        calls = regress.call_args_list[index * 3 : index * 3 + 3]
        for call, target in zip(calls, ([-2, 0, 5], [0, 0, 5], [2, 0, 0]), strict=True):
            fitting, y, evaluation = call.args[:3]
            np.testing.assert_array_equal(fitting.features, inputs.fitting.features[:3, : len(direct.factors)])
            np.testing.assert_array_equal(y, target)
            np.testing.assert_array_equal(evaluation, inputs.prediction.features[2:, : len(direct.factors)])
        np.testing.assert_array_equal(direct.order_values, [2, 3])
        np.testing.assert_array_equal(split.order_values, [-2, 3.5])
        np.testing.assert_array_equal(split.probabilities, direct.probabilities)


def test_d25_grouping_matches_rows_columns_and_coverage_before_removing_industry(monkeypatch: pytest.MonkeyPatch) -> None:
    # Sectors 0 and 1 meet the inclusive threshold. Sector 2 has only two returns, and 3 has no hits.
    industries = (0, 1, 0, 1, 0, 1, 2, 2, 3, 3, 3, -1)
    returns = (-2, 2, 0, -1, 1, 0, 1, 0, -1, 0, 0, 3)
    universe = (1, 0, 2, 3, -1, 4)
    candidate, inputs = _fold(Strategy.D25, industries, returns, universe)
    binary = Mock(wraps=tree_returns.TreeScores)
    regress = Mock(wraps=tree_returns.RegressionScores)
    monkeypatch.setattr(tree_returns, "TreeScores", binary)
    monkeypatch.setattr(tree_returns, "RegressionScores", regress)
    settings = _settings()
    scores = FitReturnModels(candidate, inputs, settings, lambda: None)
    assert len(scores) == 8
    for offset in (0, 4):
        industry, common, market, split = scores[offset : offset + 4]
        assert [item.scope for item in scores[offset : offset + 4]] == ["industry", "common_market", "market", "market"]
        for item in (industry, common):
            assert (item.hit_rows, item.return_rows, item.calibration_rows) == (6, 6, 2)
            assert np.isfinite(item.probabilities).tolist() == [True, True, False, False, False, False]
            np.testing.assert_array_equal(np.isfinite(item.order_values), np.isfinite(item.probabilities))
        assert (market.hit_rows, market.return_rows, market.calibration_rows) == (12, 12, 6)
        assert np.isfinite(market.probabilities).all()
        np.testing.assert_array_equal(split.probabilities, market.probabilities)
        width = len(industry.factors)
        hit_calls = [call for call in binary.call_args_list if call.args[1].factor_names == industry.factors]
        return_calls = [call for call in regress.call_args_list if call.args[0].factor_names == industry.factors]
        for index, rows in enumerate(([0, 2, 4], [1, 3, 5], list(range(6)), list(range(12)))):
            features = inputs.fitting.features[rows, :width]
            np.testing.assert_array_equal(hit_calls[index].args[1].features, features)
            np.testing.assert_array_equal(return_calls[index].args[0].features, features)
            np.testing.assert_array_equal(return_calls[index].args[1], inputs.fitting.returns_pct[rows])

    _, unknown = _fold(Strategy.D25, (-1,) * len(industries), returns, (-1,) * len(universe))
    ungrouped = FitReturnModels(candidate, unknown, settings, lambda: None)
    assert all(item.grouping_issue == "study_no_eligible_industries" for item in ungrouped)
    for actual, expected in zip(ungrouped, (item for item in scores if item.scope == "market"), strict=True):
        assert actual.scope == "market" and actual.model == expected.model
        np.testing.assert_array_equal(actual.probabilities, expected.probabilities)
        np.testing.assert_array_equal(actual.order_values, expected.order_values)


def test_d25_never_guesses_a_missing_industry_threshold() -> None:
    candidate, inputs = _fold(Strategy.D25, (0, 0, 0), (-2, 0, 1), (0, 0))
    settings = _settings()
    missing = replace(settings, v2=replace(settings.v2, minimum_industry_training_rows=None))
    with pytest.raises(StudyAlgorithmUnavailableError, match="study_industry_threshold_missing"):
        FitReturnModels(candidate, inputs, missing, lambda: None)


@pytest.mark.parametrize(
    ("fitting", "calibration", "evaluation", "issue"),
    (
        ((-1, -1, 0, 0, 0), (0, 0, 0, 0), (0, 0, 0, 0), "study_fitting_dates_incomplete"),
        ((0, 0, 0, 0, 0), (-1, -1, 0, 0), (0, 0, 0, 0), "study_calibration_dates_incomplete"),
        ((0, 0, 0, 0, 0), (0, -1, 0, -1), (0, 0, 0, 0), "study_calibration_single_class"),
        ((0, 0, 0, 0, 0), (0, 0, 0, 0), (-1, -1, -1, -1), "study_evaluation_uncovered"),
    ),
)
def test_d25_incomplete_industry_comparison_keeps_both_market_objectives(
    fitting: tuple[int, ...], calibration: tuple[int, ...], evaluation: tuple[int, ...], issue: str,
) -> None:
    candidate, inputs = _fold(Strategy.D25, fitting, (-1, 1, -2, 0, 1), evaluation)
    settings = _settings()
    settings = replace(settings, research=replace(settings.research, calibration_sessions=2))
    inputs = replace(
        inputs,
        fitting=replace(inputs.fitting, dates=np.array([-1, -1, 0, 0, 0], dtype=np.int32)),
        prediction=replace(
            inputs.prediction,
            dates=np.array([12, 12, 13, 13, 19, 19, 19, 19], dtype=np.int32),
            industries=np.array(calibration + evaluation, dtype=np.int32),
        ),
    )
    inputs.freeze()
    scores = FitReturnModels(replace(candidate, window=2), inputs, settings, lambda: None)
    assert [(item.scope, item.model) for item in scores] == [("market", "direct"), ("market", "split")] * 2
    for item in scores:
        assert item.grouping_issue == issue
        assert (item.hit_rows, item.return_rows, item.calibration_rows) == (5, 5, 4)
        assert np.isfinite(item.order_values).all() and np.isfinite(item.probabilities).all()


def test_d25_does_not_hide_a_failed_tree_as_incomplete_coverage(monkeypatch: pytest.MonkeyPatch) -> None:
    candidate, inputs = _fold(Strategy.D25, (0, 0, 0), (-2, 0, 1), (0, 0))
    failure = Mock(side_effect=StudyAlgorithmUnavailableError("study_lightgbm_failed"))
    monkeypatch.setattr(tree_returns, "TreeScores", failure)
    with pytest.raises(StudyAlgorithmUnavailableError, match="study_lightgbm_failed"):
        FitReturnModels(candidate, inputs, _settings(), lambda: None)
    failure.assert_called_once()
