"""Synthetic V3 paired fits and seat changes, without any historical observations."""

from dataclasses import replace
from datetime import date
from pathlib import Path
from unittest.mock import Mock, patch

import numpy as np
import pytest

from tests.training.study_settings import StudySettingsFixture
from trader.recommendation.domain.market.models import Board
from trader.recommendation.domain.publication.models import RecommendationAction, Strategy
from trader.training.domain.evaluation.return_study import (
    DailyReturnCandidate,
    RankReturnSignals,
    ReturnCandidate,
    ReturnSignal,
)
from trader.training.infra.research import study_trees
from trader.training.infra.research.rank_returns import RankModels
from trader.training.infra.research.return_models import FitReturnModels
from trader.training.infra.research.study_algorithms import StudyAlgorithmUnavailableError, StudyReturnRows
from trader.training.infra.research.study_fit import AllocateStudyMatrix, StudyFoldInputs
from trader.training.infra.research.study_scoring import FitStudyScores
from trader.training.infra.research_settings import LoadResearchPlan
from trader.training.infra.tomorrow.settings import LoadTomorrowFitSettings
from trader.training.infra.training_settings import LoadD25TrainingSettings

_CONFIG = Path(__file__).resolve().parents[5] / "config"


def test_return_grades_follow_configured_bounds_and_hit_threshold() -> None:
    settings = StudySettingsFixture()
    bounds = replace(settings.research.d25_rank_bounds, intermediate=0.75)
    target = replace(settings.v3_targets.d25, threshold_bps=120)
    updated = replace(
        settings, research=replace(settings.research, d25_rank_bounds=bounds),
        v3_targets=replace(settings.v3_targets, d25=target),
    )
    assert updated.rank_edges(Strategy.D25) == (-5, 0, 0.75, 1.2, 3)
    assert updated.rank_edges(Strategy.TOMORROW) == settings.rank_edges(Strategy.TOMORROW)
    with pytest.raises(ValueError, match="study_rank_target_outside_bounds"):
        bounds.edges(75)


def _fold(strategy: Strategy, missing_day: int | None = None) -> tuple[ReturnCandidate, StudyFoldInputs]:
    plan = LoadResearchPlan(_CONFIG, _CONFIG / "strategy.json")
    candidate = replace(DailyReturnCandidate(plan, "v3", strategy), window=2)
    days = plan.settings.calibration_sessions
    dates = (0, 1, 7, 8, *range(14, 14 + days), 19 + days)
    data = AllocateStudyMatrix(8 * len(dates), candidate)
    data.dates[:] = np.repeat(dates, 8)
    data.features[:] = np.tile(np.arange(8), len(dates))[:, None]
    gains = (-6, -5, 0, 0.5, 1, 3, 5, 8)
    data.returns_pct[:] = np.tile(gains, len(dates))
    # Two different daily group sizes after confirmed suspensions, plus a tied return.
    data.returns_pct[[0, 8, 9, 16, 17, 24]] = np.nan
    data.returns_pct[10] = 0.5
    # The early split includes the lowest grade and the float just below the hit threshold.
    threshold = candidate.target.threshold_bps / 100
    data.returns_pct[18:20] = (-6, np.nextafter(threshold, -np.inf))
    if missing_day is not None:
        data.returns_pct[data.dates == missing_day] = np.nan
    data.labels[:] = data.returns_pct >= threshold
    end = len(data.labels)
    inputs = StudyFoldInputs.from_matrix(
        data,
        fit_end=16,
        early_end=32,
        calibration_end=end - 8,
        cursor=end,
        evaluation=(),
        industry_names=(),
        weights=None,
        history_seconds=0,
        feature_seconds=0,
        cpu_start=0,
    )
    inputs.freeze()
    return candidate, inputs


@pytest.mark.parametrize("strategy", (Strategy.TOMORROW, Strategy.D25))
def test_daily_rank_uses_the_native_tree_for_each_strategy(strategy: Strategy) -> None:
    _, inputs = _fold(strategy)
    expected = (
        LoadTomorrowFitSettings(_CONFIG.parent, "v3").ranker
        if strategy is Strategy.TOMORROW else LoadD25TrainingSettings(_CONFIG.parent, "v3").fitting
    )
    with patch.object(study_trees, "RankScores", return_value=np.zeros(len(inputs.prediction.labels))) as rank:
        FitStudyScores(
            "v3",
            strategy,
            "lambdarank",
            inputs.fitting,
            inputs.early,
            inputs.prediction,
            settings=StudySettingsFixture(),
            check=lambda: None,
        )
    assert rank.call_args.kwargs["tree"] == expected


@pytest.mark.parametrize("strategy,grades", [
    (Strategy.TOMORROW, [1, 2, 2, 2, 3, 4, 5]),
    (Strategy.D25, [1, 2, 3, 4, 5, 5, 5]),
])
def test_daily_groups_and_return_targets_share_one_independent_probability(
    strategy: Strategy, grades: list[int],
) -> None:
    candidate, inputs = _fold(strategy)
    settings = StudySettingsFixture()
    if strategy is Strategy.TOMORROW:
        tree = replace(settings.v3_tomorrow, minimum_leaf_rows=1, boosting_rounds=5, early_stopping_rounds=2)
        settings = replace(settings, v3_tomorrow=tree)
    else:
        tree = replace(settings.v3_d25, minimum_leaf_rows=1, boosting_rounds=5, early_stopping_rounds=2)
        settings = replace(settings, v3_d25=tree)
    with patch.object(study_trees.lgb, "train", wraps=study_trees.lgb.train) as train:
        scores = FitReturnModels(candidate, inputs, settings, lambda: None)
    assert len(scores) == 4 and train.call_count == 6
    for index, factors in enumerate((candidate.base_factors, candidate.factors)):
        binary, regression, graded = train.call_args_list[3 * index:3 * index + 3]
        assert binary.args[1].get_group().tolist() == [8, 8]
        assert binary.kwargs["valid_sets"][0].get_group().tolist() == [8, 8]
        np.testing.assert_array_equal(binary.args[1].get_label(), inputs.fitting.labels)
        assert regression.args[0]["objective"] == "regression"
        assert regression.args[0]["metric"] == "l2"
        returns = inputs.fitting.returns_pct
        np.testing.assert_array_equal(regression.args[1].get_label(), returns[np.isfinite(returns)])
        validation = inputs.early.returns_pct
        np.testing.assert_allclose(
            regression.kwargs["valid_sets"][0].get_label(), validation[np.isfinite(validation)],
        )
        assert graded.args[0]["objective"] == "lambdarank"
        assert graded.args[0]["metric"] == "ndcg" and graded.args[0]["ndcg_eval_at"] == [6]
        for fit in (binary, regression, graded):
            assert fit.args[0]["max_depth"] == tree.max_depth
            assert fit.args[0]["num_leaves"] == tree.num_leaves
            assert fit.kwargs["num_boost_round"] == tree.boosting_rounds
            assert fit.kwargs["callbacks"][1].stopping_rounds == tree.early_stopping_rounds
        for fit in (regression, graded):
            np.testing.assert_allclose(fit.args[1].get_weight(), [6.5 / 7] * 7 + [6.5 / 6] * 6)
            np.testing.assert_allclose(
                fit.kwargs["valid_sets"][0].get_weight(), [6.5 / 6] * 6 + [6.5 / 7] * 7,
            )
        assert graded.args[1].get_group().tolist() == [7, 6]
        assert graded.args[1].get_label().tolist() == grades + [grades[2], *grades[2:]]
        early, = graded.kwargs["valid_sets"]
        assert early.get_group().tolist() == [6, 7]
        assert early.get_label().tolist() == [0, 3, *grades[3:]] + grades
        direct, ranked = scores[2 * index:2 * index + 2]
        assert (direct.model, ranked.model) == ("direct", "lambdarank_graded")
        assert direct.factors == ranked.factors == factors
        assert direct.hit_rows == ranked.hit_rows == 16
        assert direct.return_rows == ranked.return_rows == 13
        assert direct.calibration_rows == ranked.calibration_rows == len(inputs.calibration_labels)
        np.testing.assert_array_equal(direct.probabilities, ranked.probabilities)
        assert np.all((ranked.probabilities >= 0) & (ranked.probabilities <= 1))
        assert direct.order_values.shape == ranked.order_values.shape == (8,)
        assert not np.array_equal(direct.order_values, ranked.order_values)

    labels = inputs.calibration_labels.copy()
    labels[::8] = 1
    labels.flags.writeable = False
    changed = FitReturnModels(candidate, replace(inputs, calibration_labels=labels), settings, lambda: None)
    for before, after in zip(scores, changed, strict=True):
        np.testing.assert_array_equal(before.order_values, after.order_values)
        assert not np.array_equal(before.probabilities, after.probabilities)


def test_regression_without_early_split_keeps_v2_row_weights_and_fixed_rounds() -> None:
    _, inputs = _fold(Strategy.TOMORROW)
    settled = StudyReturnRows(inputs.fitting)
    tree = replace(StudySettingsFixture().v2, minimum_leaf_rows=1, boosting_rounds=3)
    with patch.object(study_trees.lgb, "train", wraps=study_trees.lgb.train) as train:
        study_trees.RegressionScores(
            settled, settled.returns_pct.astype(np.float64), inputs.prediction.features, lambda: None, tree=tree,
        )
    assert train.call_args.args[1].get_weight() is None
    assert train.call_args.kwargs["num_boost_round"] == 3
    assert "valid_sets" not in train.call_args.kwargs


@pytest.mark.parametrize("missing_day", (1, 7))
def test_lost_fitting_or_early_day_rejects_the_entire_pair(missing_day: int) -> None:
    candidate, inputs = _fold(Strategy.D25, missing_day)
    result = Mock()
    with pytest.raises(StudyAlgorithmUnavailableError, match="study_required_date_without_model_rows"):
        next(RankModels(candidate, inputs, StudySettingsFixture(), lambda: None, result))
    result.assert_not_called()


def test_only_the_sixth_seat_changes_when_two_uncapped_ranks_swap() -> None:
    day = date(2025, 1, 6)
    codes = ("600001", "600002", "600003", "600004", "300001", "300002", "300003", "600005")
    signals = tuple(
        ReturnSignal(
            code, Board.MAIN if code.startswith("6") else Board.CHINEXT,
            index / 10, 8.0 - index, RecommendationAction.EXECUTABLE,
        )
        for index, code in enumerate(codes)
    )
    before = RankReturnSignals(day, signals)
    swapped = (
        *signals[:5], replace(signals[5], order_value=signals[6].order_value),
        replace(signals[6], order_value=signals[5].order_value), signals[7],
    )
    after = RankReturnSignals(day, swapped)
    assert before.seats.selected == codes[:6]
    assert after.seats.selected == (*codes[:5], codes[6])
