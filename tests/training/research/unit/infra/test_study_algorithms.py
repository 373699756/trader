"""Check the study boundary, scoring algebra and CPU networks with synthetic inputs."""

from __future__ import annotations

import sys
from collections.abc import Callable, Iterable
from dataclasses import replace
from datetime import date
from typing import NoReturn, cast
from unittest.mock import Mock

import numpy as np
import pytest

from trader.recommendation.domain.outcomes.prediction_target import PredictionTarget
from trader.recommendation.domain.publication.models import Strategy
from trader.training.application.research_commands import KronosEvidence
from trader.training.domain.evaluation.study_coefficients import StudyCoefficients
from trader.training.domain.evaluation.study_factors import STUDY_FACTOR_NAMES
from trader.training.domain.evaluation.study_schedule import (
    INTERACTION_FACTORS,
    INTERACTION_PAIRS,
    TCN_BATCH_ROWS,
    StudyCandidate,
    StudyWorkspaceBytes,
)
from trader.training.infra.research import study_algorithms, study_trees
from trader.training.infra.research.study_algorithms import (
    DailyGroups,
    FrozenKronosMini,
    StudyAlgorithms,
    StudyAlgorithmUnavailableError,
    StudyMatrix,
    TomorrowAuxiliaryTargets,
)
from trader.training.infra.research.study_scoring import FitStudyScores

_PROBE = KronosEvidence("a" * 64, date(2020, 1, 1), "b" * 64, 0.1, 1024, 512)


def _matrix(day: int, *, sequence: bool = False, blind: bool = False) -> StudyMatrix:
    shape = (4, 360) if sequence else (4, 6)
    return StudyMatrix(
        np.arange(np.prod(shape), dtype=np.float32).reshape(shape),
        np.array([-1] * 4 if blind else [0, 1, 0, 1], dtype=np.int8),
        np.array([np.nan] * 4 if blind else [-5, 8, 3, 5], dtype=np.float32),
        np.array([day, day, day + 1, day + 1], dtype=np.int32),
        np.array([2, 3, -1, 2], dtype=np.int32),
        np.array([1, 1, 0, 0], dtype=np.int8),
    )


def _check() -> None:
    pass


def test_d25_excludes_auxiliary_targets_and_blends() -> None:
    for strategy in (Strategy.TOMORROW, Strategy.D25):
        assert StudyAlgorithms("v1", strategy)[0] == "logistic"
        assert StudyAlgorithms("v2", strategy)[0] == "lightgbm"
        assert StudyAlgorithms("v3", strategy)[0] == "lambdarank"
        assert StudyAlgorithms("v5", strategy)[0] == "tcn"
    assert "tree_oos" in StudyAlgorithms("v2", Strategy.TOMORROW)
    assert "catboost_market" in StudyAlgorithms("v2", Strategy.D25)
    assert "rankglu" in StudyAlgorithms("v3", Strategy.D25)
    assert not set(StudyAlgorithms("v2", Strategy.D25)) & {"tree_oos", "tree_equal", "tree_auxiliary"}
    assert "tcn_auxiliary" not in StudyAlgorithms("v5", Strategy.D25)
    assert "tcn_no_sequence" in StudyAlgorithms("v5", Strategy.D25)
    assert "tcn_no_sequence" not in StudyAlgorithms("v5", Strategy.TOMORROW)
    with pytest.raises(StudyAlgorithmUnavailableError, match="study_algorithm_invalid"):
        FitStudyScores("v5", Strategy.D25, "tcn_auxiliary", _matrix(0), _matrix(7), _matrix(14), check=_check)
    with pytest.raises(StudyAlgorithmUnavailableError, match="study_strategy_invalid"):
        StudyAlgorithms("v1", Strategy.LONG)


def test_partition_checks_precede_fitting_and_do_not_consume_prediction_outcomes(monkeypatch: pytest.MonkeyPatch) -> None:
    fit = _matrix(0)
    early = _matrix(7)
    prediction = _matrix(14, blind=True)
    native = Mock(return_value=(0.0, np.ones(6)))
    monkeypatch.setattr(study_algorithms, "FitBinaryLogistic", native)
    with pytest.raises(StudyAlgorithmUnavailableError, match="study_date_overlap"):
        FitStudyScores("v1", Strategy.D25, "logistic", fit, _matrix(6), prediction, check=_check)
    with pytest.raises(StudyAlgorithmUnavailableError, match="study_date_overlap"):
        FitStudyScores("v1", Strategy.D25, "logistic", fit, early, _matrix(13, blind=True), check=_check)
    with pytest.raises(StudyAlgorithmUnavailableError, match="study_unsettled_labels"):
        FitStudyScores("v1", Strategy.D25, "logistic", _matrix(0, blind=True), early, prediction, check=_check)
    for algorithm in ("logistic_daily_zscore", "logistic_daily_percentile"):
        with pytest.raises(StudyAlgorithmUnavailableError, match="study_unsettled_labels"):
            FitStudyScores("v1", Strategy.D25, algorithm, fit, _matrix(7, blind=True), prediction, check=_check)
        for invalid in (-2, 2):
            malformed = replace(fit, labels=np.array([0, 1, invalid, 1], dtype=np.int8))
            with pytest.raises(StudyAlgorithmUnavailableError, match="study_unsettled_labels"):
                FitStudyScores("v1", Strategy.D25, algorithm, malformed, early, prediction, check=_check)
    with pytest.raises(StudyAlgorithmUnavailableError, match="study_coordinates_invalid"):
        replace(fit, dates=fit.dates[::-1])
    with pytest.raises(StudyAlgorithmUnavailableError, match="study_feature_shape_invalid"):
        FitStudyScores("v5", Strategy.D25, "tcn", fit, early, prediction, check=_check)
    with pytest.raises(InterruptedError):
        FitStudyScores("v1", Strategy.D25, "logistic", fit, early, prediction, check=Mock(side_effect=InterruptedError))
    with pytest.raises(StudyAlgorithmUnavailableError, match="study_interaction_columns_missing"):
        FitStudyScores("v1", Strategy.D25, "logistic_interactions", fit, early, prediction, check=_check)
    native.assert_not_called()
    scores = FitStudyScores("v1", Strategy.D25, "logistic", fit, early, prediction, check=_check)
    native.assert_called_once()
    design, y, ridge, _ = native.call_args.args
    assert design.shape == (4, 6) and ridge == 10
    np.testing.assert_allclose(design.mean(axis=0), 0, atol=1e-12)
    np.testing.assert_array_equal(y, fit.labels)
    assert scores.shape == (4,) and scores.dtype == np.float64
    assert np.isnan(scores).tolist() == [False, False, True, False]


@pytest.mark.parametrize("strategy,width", ((Strategy.TOMORROW, 6), (Strategy.D25, 10)))
def test_five_named_interactions_survive_reordered_factors_in_a_combined_arm(
    strategy: Strategy, width: int, monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert set(INTERACTION_FACTORS) <= set(STUDY_FACTOR_NAMES)
    columns = {
        "industry_strength": [20, 10, 60, 90], "amount_to_20d_average": [3, 2, 1, 4],
        "breakout_deviation_pct": [-1, 0, 1, 2], "volume_to_5d_average": [3, 4, 2, 1],
        "market_breadth": [30, 30, 60, 60], "relative_strength_5d": [80, 60, 30, 60],
        "volatility_compression": [1, 0.5, 0.25, 1], "breakout_20d": [60, 70, 80, 100],
        "return_5d": [5, 10, 20, -10], "upper_shadow_ratio": [0, 0.5, 0.25, 1],
        "return_3d": [100, 100, 100, 100],
    }
    names = ("return_3d", *reversed(INTERACTION_FACTORS))
    extra = np.array([columns[name] for name in names], dtype=np.float32).T
    matrix = np.column_stack((np.zeros((4, width), dtype=np.float32), extra))
    fitting, early, prediction = (
        replace(_matrix(day, blind=day == 14), features=matrix, factor_names=names) for day in (0, 7, 14)
    )
    native = Mock(return_value=(0.0, np.ones(matrix.shape[1] + 5)))
    monkeypatch.setattr(study_algorithms, "FitBinaryLogistic", native)
    FitStudyScores("v1", strategy, "logistic_interactions", fitting, early, prediction, check=_check)
    expected = np.array([
        [60, 20, 60, 360], [-3, 0, 2, 2], [2400, 1800, 1800, 3600], [60, 35, 20, 100], [0, 5, 5, -10],
    ]).T
    np.testing.assert_allclose(
        native.call_args.args[0][:, -5:], (expected - expected.mean(axis=0)) / expected.std(axis=0),
    )
    inconsistent = replace(prediction, factor_names=tuple(reversed(names)))
    with pytest.raises(StudyAlgorithmUnavailableError, match="study_partition_factor_mismatch"):
        FitStudyScores("v1", strategy, "logistic_interactions", fitting, early, inconsistent, check=_check)
    native.assert_called_once()


def test_workspace_accounts_for_the_five_extra_design_columns_only_in_the_interaction_arm() -> None:
    candidate = StudyCandidate(
        "v1", PredictionTarget(Strategy.TOMORROW, 500), "logistic_interactions", 500, INTERACTION_FACTORS,
    )
    comparison = replace(candidate, algorithm="logistic")
    extra = StudyWorkspaceBytes(100, 12, candidate) - StudyWorkspaceBytes(100, 12, comparison)
    assert len(INTERACTION_PAIRS) == 5
    assert extra == (500 + 20 + 12) * 100 * 3 * 5 * 8


@pytest.mark.parametrize("strategy", (Strategy.TOMORROW, Strategy.D25))
def test_v5_workspace_covers_dense_arrays_and_rejects_excess_calibration_history(strategy: Strategy) -> None:
    target = PredictionTarget(strategy, 500 if strategy is Strategy.TOMORROW else 100)
    candidate = StudyCandidate("v5", target, "tcn", 250, ())
    sizes = [StudyWorkspaceBytes(4400, 20, replace(candidate, window=window)) for window in (61, 120, 250)]
    budget = 3 * 1024**3
    dense = 4400 * (250 + 20 + 20 + 20) * (candidate.width * 4 + 14)
    assert sizes[0] < sizes[1] < sizes[2] < budget
    assert sizes[2] > dense + 384 * 1024**2
    assert StudyWorkspaceBytes(4400, 20, replace(candidate, calibration="logistic_120")) > budget
    regime = StudyWorkspaceBytes(4400, 20, replace(candidate, algorithm="tcn_regime"))
    kronos = StudyWorkspaceBytes(4400, 20, replace(candidate, algorithm="kronos_mini"))
    assert sizes[2] < regime < kronos < budget
    if strategy is Strategy.TOMORROW:
        assert sizes[2] < StudyWorkspaceBytes(4400, 20, replace(candidate, algorithm="tcn_auxiliary")) < budget


def test_d25_tcn_passes_only_industry_positions_and_restores_prediction_order(monkeypatch: pytest.MonkeyPatch) -> None:
    pytest.importorskip("torch")
    from trader.training.infra.research import study_networks

    # Industry 2 qualifies, 3 has too few rows, 4 has a single class and -1 is unknown.
    n = 15000
    fit = StudyMatrix(
        np.broadcast_to(np.arange(360, dtype=np.float32), (n, 360)),
        np.tile(np.array([0, 1, 0, 1, 0, 0], dtype=np.int8), n // 6),
        np.zeros(n, dtype=np.float32), np.zeros(n, dtype=np.int32),
        np.tile(np.array([2, 3, 4, 2, -1, 4], dtype=np.int32), n // 6), np.zeros(n, dtype=np.int8),
    )
    prediction = _matrix(14, sequence=True, blind=True)
    prediction = replace(
        prediction, features=np.resize(prediction.features, (5, 360)), labels=np.full(5, -1, dtype=np.int8),
        returns_pct=np.full(5, np.nan, dtype=np.float32), dates=np.full(5, 14, dtype=np.int32),
        industries=np.array([2, 3, -1, 4, 2], dtype=np.int32), regimes=np.zeros(5, dtype=np.int8),
    )
    network = Mock(return_value=np.array([7.0, 9.0]))
    monkeypatch.setattr(study_networks, "_sequence_scores", network)
    scores = FitStudyScores("v5", Strategy.D25, "tcn", fit, _matrix(7, sequence=True), prediction, check=_check)
    np.testing.assert_allclose(scores, [7, np.nan, np.nan, np.nan, 9])
    network.assert_called_once()
    training, future = network.call_args.args[2:4]
    assert training.features is fit.features and future.features is prediction.features
    np.testing.assert_array_equal(training.indices, np.flatnonzero(fit.industries == 2))
    np.testing.assert_array_equal(future.indices, [0, 4])
    np.testing.assert_array_equal(training.positions(0), training.indices[:TCN_BATCH_ROWS])
    assert len(training.positions(19 * TCN_BATCH_ROWS)) == 5000 % TCN_BATCH_ROWS


def test_d25_sequence_ablation_matches_the_same_tcn_fitted_on_zero_history(monkeypatch: pytest.MonkeyPatch) -> None:
    pytest.importorskip("torch")
    from trader.training.infra.research import study_networks

    # Lower only the industry row minimum for this four-row fixture. Keep all ten training epochs.
    monkeypatch.setattr(study_networks, "_TCN", replace(study_networks._TCN, minimum_industry_training_rows=4))
    steps = np.arange(63 * 6, dtype=np.float32).reshape(63, 6)
    steps.flags.writeable = False

    def score(algorithm: str, history: np.ndarray) -> np.ndarray:
        windows = study_algorithms.StudySequenceWindows(history, np.arange(4, dtype=np.int64))

        def partition(day: int) -> StudyMatrix:
            rows = _matrix(day, blind=day == 14)
            return replace(rows, features=rows.features[:, :5], industries=np.zeros(4, dtype=np.int32), sequences=windows)

        return FitStudyScores(
            "v5",
            Strategy.D25,
            algorithm,
            partition(0),
            partition(7),
            partition(14),
            check=_check,
        )

    actual = score("tcn_no_sequence", steps)
    expected = score("tcn", np.zeros_like(steps))
    assert np.isfinite(actual).all() and np.ptp(actual) > 0
    np.testing.assert_array_equal(actual, expected)
    np.testing.assert_array_equal(steps.ravel(), np.arange(steps.size))


def test_kronos_context_is_gathered_in_batches_before_transform_fitting(monkeypatch: pytest.MonkeyPatch) -> None:
    pytest.importorskip("torch")
    from trader.training.infra.research import study_networks

    n = TCN_BATCH_ROWS + 1
    training = StudyMatrix(
        np.arange(n * 360, dtype=np.float32).reshape(n, 360), np.arange(n, dtype=np.int8) % 2,
        np.zeros(n, dtype=np.float32), np.full(n, 10, dtype=np.int32),
        np.zeros(n, dtype=np.int32), np.zeros(n, dtype=np.int8),
    )
    encoder = Mock(side_effect=lambda history: history[:, -1, :2])
    model = FrozenKronosMini(encoder, "a" * 64, _PROBE, 9)

    def inspect(batches: Iterable[np.ndarray], auxiliary: int, check: Callable[[], None]) -> NoReturn:
        values = tuple(batches)
        assert auxiliary == 2 and tuple(len(x) for x in values) == (TCN_BATCH_ROWS, 1)
        np.testing.assert_array_equal(np.vstack(values)[:, :2], training.features[:, -6:-4])
        np.testing.assert_array_equal(np.vstack(values)[:, 2:], training.features)
        raise InterruptedError

    monkeypatch.setattr(study_networks, "FitTcnBatchTransforms", inspect)
    with pytest.raises(InterruptedError):
        FitStudyScores(
            "v5", Strategy.TOMORROW, "kronos_mini", training, _matrix(20, sequence=True),
            _matrix(30, sequence=True, blind=True), check=_check, kronos=model,
        )
    assert [call.args[0].shape for call in encoder.call_args_list] == [(TCN_BATCH_ROWS, 60, 6), (1, 60, 6)]


def test_regime_and_industry_routing_never_substitute_a_global_model(monkeypatch: pytest.MonkeyPatch) -> None:
    native = Mock(side_effect=[(1.0, np.zeros(6)), (2.0, np.zeros(6))])
    monkeypatch.setattr(study_algorithms, "FitBinaryLogistic", native)
    incoming = replace(_matrix(14, blind=True), regimes=np.array([1, 1, -1, -1], dtype=np.int8))
    coefficients: list[StudyCoefficients] = []
    scores = FitStudyScores(
        "v1", Strategy.TOMORROW, "logistic_experts", _matrix(0), _matrix(7), incoming,
        check=_check, collect_coefficients=coefficients.append,
    )
    assert native.call_count == 1
    assert coefficients == [StudyCoefficients(1, (0.0,) * 6)]
    np.testing.assert_allclose(scores, [1.0, 1.0, np.nan, np.nan])
    tree = Mock()
    monkeypatch.setattr(study_trees, "FitD25LightGBM", tree)
    uncovered = FitStudyScores("v2", Strategy.D25, "lightgbm", _matrix(0), _matrix(7), incoming, check=_check)
    assert np.isnan(uncovered).all()
    tree.assert_not_called()


@pytest.mark.parametrize("algorithm", ("logistic_daily_zscore", "logistic_daily_percentile"))
def test_daily_scale_respects_ties_and_never_pools_later_days(
    algorithm: str, monkeypatch: pytest.MonkeyPatch,
) -> None:
    weights = np.array([1.0, 0, 0, 0, 0, 0])
    native = Mock(return_value=(0, weights))
    monkeypatch.setattr(study_algorithms, "FitBinaryLogistic", native)
    future = _matrix(14, blind=True)
    future.features[2:, 0] = 10000
    coefficients: list[StudyCoefficients] = []
    result = FitStudyScores(
        "v1", Strategy.TOMORROW, algorithm, _matrix(0), _matrix(7), future,
        check=_check, collect_coefficients=coefficients.append,
    )
    assert coefficients == [StudyCoefficients(None, (1.0, 0.0, 0.0, 0.0, 0.0, 0.0))]
    np.testing.assert_allclose(result, [-1, 1, 0, 0])
    np.testing.assert_allclose(native.call_args.args[0][:, 0], [-1, 1, -1, 1])
    assert future.features[2:, 0].tolist() == [10000, 10000]


def test_auxiliary_targets_use_the_fitting_day_universe_and_exact_edges() -> None:
    fitting = _matrix(0)
    weak, strong, downside, excess = TomorrowAuxiliaryTargets(fitting)
    assert weak.tolist() == [0, 1, 1, 1]
    assert strong.tolist() == [0, 1, 0, 0]
    assert downside.tolist() == [1, 0, 0, 0]
    assert excess.tolist() == [-6.5, 6.5, -1, 1]
    with pytest.raises(StudyAlgorithmUnavailableError, match="auxiliary_returns_missing"):
        TomorrowAuxiliaryTargets(_matrix(0, blind=True))
    left, right = np.array([0.8, 0.2]), np.array([0.2, 0.8])
    assert study_trees._combination_weight(left, right, np.array([1, 0], dtype=np.int8)) == 1
    assert study_trees._combination_weight(left, right, np.array([0, 1], dtype=np.int8)) == 0
    with pytest.raises(StudyAlgorithmUnavailableError, match="weights_unidentified"):
        study_trees._combination_weight(left, left, fitting.labels[:2])


def test_missing_optional_dependency_is_local_to_the_selected_candidate(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setitem(sys.modules, "catboost", None)
    with pytest.raises(StudyAlgorithmUnavailableError, match="study_catboost_unavailable"):
        FitStudyScores("v2", Strategy.TOMORROW, "catboost", _matrix(0), _matrix(7), _matrix(14, blind=True), check=_check)
    assert StudyAlgorithms("v1", Strategy.D25)[0] == "logistic"
    monkeypatch.setattr(study_trees, "FitD25LightGBM", Mock(side_effect=study_trees.lgb.basic.LightGBMError("invalid")))
    with pytest.raises(StudyAlgorithmUnavailableError, match="study_lightgbm_failed"):
        FitStudyScores("v2", Strategy.TOMORROW, "lightgbm", _matrix(0), _matrix(7), _matrix(14, blind=True), check=_check)


def test_tomorrow_auxiliary_combiner_only_learns_from_later_out_of_sample_scores(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fitting = _matrix(0)
    early = replace(_matrix(7), labels=1 - fitting.labels, features=fitting.features + 100)
    future = replace(_matrix(14, blind=True), features=fitting.features + 200)
    tree = Mock(return_value=lambda x: x[:, 0].astype(np.float64))
    logistic = Mock(return_value=(0, np.ones(5)))
    monkeypatch.setattr(study_trees, "_lightgbm", tree)
    monkeypatch.setattr(study_trees, "FitBinaryLogistic", logistic)
    scores = FitStudyScores("v2", Strategy.TOMORROW, "tree_auxiliary", fitting, early, future, check=_check)
    assert tree.call_count == 5 and all(call.args[0] is fitting for call in tree.call_args_list)
    assert [call.kwargs["regression"] for call in tree.call_args_list] == [False] * 4 + [True]
    np.testing.assert_array_equal(logistic.call_args.args[0][:, 0], early.features[:, 0])
    np.testing.assert_array_equal(logistic.call_args.args[1], early.labels)
    np.testing.assert_array_equal(scores, future.features[:, 0] * 5)


@pytest.mark.parametrize("algorithm,level", (("lambdarank_6", 6), ("lambdarank_graded", 10), ("lambdarank_20", 20)))
def test_daily_rank_variants_keep_time_groups_and_raw_scores(
    algorithm: str, level: int, monkeypatch: pytest.MonkeyPatch,
) -> None:
    model = Mock()
    model.predict.return_value = [-2, 3, 0, 8]
    stub = Mock(return_value=model)
    monkeypatch.setattr(study_trees.lgb, "train", stub)
    scores = FitStudyScores("v3", Strategy.TOMORROW, algorithm, _matrix(0), _matrix(7), _matrix(14, blind=True), check=_check)
    assert scores.tolist() == [-2, 3, 0, 8]
    parameters, rows = stub.call_args.args
    assert parameters["ndcg_eval_at"] == [6] and parameters["lambdarank_truncation_level"] == level
    assert rows.group.tolist() == [2, 2] and model.predict.call_args.kwargs["raw_score"]
    assert rows.label.tolist() == ([1, 5, 3, 4] if algorithm == "lambdarank_graded" else [0, 1, 0, 1])


@pytest.mark.parametrize("algorithm", ("lambdarank_percentile", "rank_xendcg"))
def test_rank_objectives_keep_ties_local_and_the_future_blind(algorithm: str, monkeypatch: pytest.MonkeyPatch) -> None:
    assert algorithm not in StudyAlgorithms("v3", Strategy.D25)
    model = Mock()
    model.predict.return_value = [0, 1, 2, 3]
    train = Mock(return_value=model)
    monkeypatch.setattr(study_trees.lgb, "train", train)
    fitting = replace(_matrix(0), returns_pct=np.array([5.0, 5.000000001, -1.0, -1.0]))
    FitStudyScores("v3", Strategy.TOMORROW, algorithm, fitting, _matrix(7), _matrix(14, blind=True), check=_check)
    params, rows = train.call_args.args
    early, = train.call_args.kwargs["valid_sets"]
    assert params["ndcg_eval_at"] == [6]
    assert rows.group.tolist() == early.group.tolist() == [2, 2]
    if algorithm == "rank_xendcg":
        assert params["objective"] == "rank_xendcg" and params["objective_seed"] == 0
        assert "lambdarank_truncation_level" not in params
        assert rows.label.tolist() == early.label.tolist() == [0, 1, 0, 1]
    else:
        assert params["objective"] == "lambdarank"
        assert rows.label.tolist() == [0, 5, 1, 1]
        assert early.label.tolist() == [0, 5, 0, 5]
        missing = replace(fitting, returns_pct=np.array([np.nan, 5, -1, -1]))
        with pytest.raises(StudyAlgorithmUnavailableError, match="study_grade_returns_missing"):
            FitStudyScores("v3", Strategy.TOMORROW, algorithm, missing, _matrix(7), _matrix(14, blind=True), check=_check)


def test_ranking_labels_and_pairs_respect_day_boundaries() -> None:
    assert DailyGroups(np.array([2, 2, 3, 5, 5, 5], dtype=np.int32)) == (2, 1, 3)
    gains = np.array([-5.1, -5, 0, 0.5, 1, 3, 5, 8], dtype=np.float32)
    assert study_trees.Relevance(Strategy.TOMORROW, gains).tolist() == [0, 1, 2, 2, 2, 3, 4, 5]
    assert study_trees.Relevance(Strategy.D25, gains).tolist() == [0, 1, 2, 3, 4, 5, 5, 5]
    labels = np.array([1, 0, 1, 0, 1, 0, 1, 0], dtype=np.int8)
    scores = np.arange(8, dtype=np.float64)[::-1]
    good, bad = study_algorithms.HeadPairs(labels, scores)
    assert np.all(labels[good] == 1) and np.all(labels[bad] == 0)
    pairs = set(zip(good, bad, strict=True))
    assert (6, 1) in pairs and (6, 7) not in pairs and len(pairs) == len(good)
    data = Mock()
    data.get_group.return_value = [4, 4]
    data.get_label.return_value = labels
    gradient, curvature = study_trees._head_objective(scores, data)
    assert np.all(gradient[labels == 1] < 0) and np.all(gradient[labels == 0] > 0)
    assert np.all(curvature > 0)
    np.testing.assert_allclose(gradient.reshape(2, 4).sum(axis=1), 0, atol=1e-12)


def test_kronos_requires_verified_frozen_local_evidence_before_invoking_the_encoder() -> None:
    encoder = Mock()
    model = FrozenKronosMini(encoder, "a" * 64, _PROBE, 9)
    model.verify(10)
    fit, early, prediction = (_matrix(day, sequence=True, blind=day == 30) for day in (10, 20, 30))
    for candidate, code in (
        (None, "artifact_missing"),
        (replace(model, encoder_sha256="b" * 64), "artifact_untrusted"),
        (replace(model, last_pretraining_day=None), "cutoff_unverified"),
        (replace(model, last_pretraining_day=10), "cutoff_unverified"),
        (replace(model, evidence=cast(KronosEvidence, True)), "resources_unverified"),
    ):
        with pytest.raises(StudyAlgorithmUnavailableError, match=code):
            FitStudyScores("v5", Strategy.TOMORROW, "kronos_mini", fit, early, prediction, check=_check, kronos=candidate)
    encoder.assert_not_called()


def test_network_shapes_and_cpu_only_forward_without_fitting(monkeypatch: pytest.MonkeyPatch) -> None:
    torch = pytest.importorskip("torch")
    from trader.training.infra.research import study_networks
    from trader.training.infra.tcn.network import PreserveTcnRuntime

    with PreserveTcnRuntime(), torch.random.fork_rng(devices=[]), torch.inference_mode():
        torch.set_num_threads(1)
        ranker = study_networks.RankGLU(6)
        assert ranker(torch.ones(4, 6)).shape == (4,)
        matrix = _matrix(14, sequence=True, blind=True)
        x = study_networks._context("tcn_regime", matrix.features, matrix.regimes, None, _check)
        assert x.shape == (4, 363)
        np.testing.assert_array_equal(x[:, 3:], matrix.features)
        assert study_networks._TCN.epochs == 18
        network = study_networks.MultiScaleTcn(3, attention=True, heads=3)
        result = network(torch.from_numpy(x))
        assert result.shape == (4, 3) and result.device.type == "cpu" and torch.isfinite(result).all()
    native = Mock()
    native.return_value.logits.return_value = np.column_stack((np.zeros((4, 2)), np.arange(4) + np.log(2.0)))
    monkeypatch.setattr(study_networks, "FitMulticlassTcn", native)
    inputs = _matrix(0, sequence=True)
    prediction = _matrix(14, sequence=True, blind=True)
    result = FitStudyScores("v5", Strategy.TOMORROW, "tcn", inputs, _matrix(7, sequence=True), prediction, check=_check)
    np.testing.assert_allclose(result, [0, 1, 2, 3])
    assert native.call_args.args[0].features is inputs.features
    assert native.call_args.args[1].epochs == 18 and native.call_args.args[2] == 1
