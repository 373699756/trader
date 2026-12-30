"""A sector's model and contribution to the fold prior depend only on fitting observations."""

from collections.abc import Iterator
from dataclasses import replace
from datetime import date, timedelta
from decimal import Decimal
from pathlib import Path
from unittest.mock import Mock

import numpy as np
import pytest
from numpy.typing import NDArray

from tests.training.study_settings import StudySettingsFixture
from trader.download.domain.history_revision import HistoryTrainingPoint
from trader.recommendation.domain.market.models import Board
from trader.recommendation.domain.outcomes.prediction_target import EvaluateReturnClass, PredictionTarget
from trader.recommendation.domain.publication.models import Strategy
from trader.training.application.daily_study import ExecuteDailyStudy
from trader.training.application.research_commands import DailyStudyCommand
from trader.training.domain.evaluation.history_qualification import HistoryCoverage, HistoryDayQualification
from trader.training.domain.evaluation.study_inputs import StudyDay, StudyIndustryReceipt, StudySecurity
from trader.training.domain.evaluation.study_run import StudyIndustryFit, StudyInputCoverage
from trader.training.domain.evaluation.study_schedule import StudyCandidate, StudySplit
from trader.training.domain.evaluation.study_selection import RankStudySignals, StudySignal
from trader.training.entrypoints.daily_study_projection import ProjectDailyStudy
from trader.training.infra.d25.v2.probability import FitD25LightGBM
from trader.training.infra.memory_admission import TrainingMemoryBudget
from trader.training.infra.probability_calibration import CalibratedOutcomes, FitOutcomeCalibration
from trader.training.infra.research import study_fit, study_trees
from trader.training.infra.research.study_algorithms import (
    MARKET_RECENCY_ALGORITHMS,
    StudyAlgorithms,
    StudyAlgorithmUnavailableError,
    StudyIndustryGroups,
    StudyMatrix,
    UsesStudyIndustryModels,
)
from trader.training.infra.research.study_calibration import CalibrateStudyScores
from trader.training.infra.research.study_features import StudyFeatureRow, StudyPopulation
from trader.training.infra.research.study_fit import StudyFitRunner
from trader.training.infra.research.study_history import StudyHistory
from trader.training.infra.research.study_scoring import FitStudyScores
from trader.training.infra.research_settings import LoadResearchPlan
from trader.training.infra.sample_index import TrainingSampleMatrix
from trader.training.infra.tomorrow.tree import TomorrowTreeScores
from trader.training.infra.tomorrow.v2.model import FitTomorrowClassifier


def _matrix(industries: NDArray[np.int32], day: int, *, blind: bool = False) -> StudyMatrix:
    size = len(industries)
    labels = (np.arange(size) % 2).astype(np.int8)
    labels[industries == 2] = 1
    if blind:
        labels.fill(-1)
    return StudyMatrix(
        np.zeros((size, 9), dtype=np.float32),
        labels,
        np.full(size, np.nan, dtype=np.float32),
        np.full(size, day, dtype=np.int32),
        industries,
        np.zeros(size, dtype=np.int8),
    )


@pytest.mark.parametrize("strategy", (Strategy.TOMORROW, Strategy.D25))
def test_binary_study_and_three_class_head_share_inputs_but_keep_separate_targets(strategy: Strategy) -> None:
    settings = StudySettingsFixture()
    tree = settings.v2
    target = PredictionTarget(strategy, 500 if strategy is Strategy.TOMORROW else 100)
    candidate = StudyCandidate("v2", target, "lightgbm", 500, ())
    horizon = 1 if strategy is Strategy.TOMORROW else 4
    classes = tuple(
        EvaluateReturnClass(target, Decimal(100), (close,) * horizon)
        for close in (Decimal(99), Decimal(100) + Decimal(target.threshold_bps) / 100, Decimal(100))
    )
    assert classes == (0, 2, 1)
    # Exactly 500 dates x 40 rows in one industry, then six previously unseen signals.
    def matrix(size: int, start: int, *, blind: bool = False) -> StudyMatrix:
        index = np.arange(size)
        return StudyMatrix(
            np.repeat((index % 31).astype(np.float32)[:, None], 6, axis=1),
            np.full(size, -1, dtype=np.int8) if blind else (index % 2).astype(np.int8),
            np.full(size, np.nan, dtype=np.float32) if blind else np.resize(
                np.array([-1.0, target.threshold_bps / 100, 0.0, target.threshold_bps / 100], dtype=np.float32), size,
            ),
            (start + index // 40).astype(np.int32), np.zeros(size, dtype=np.int32), np.zeros(size, dtype=np.int8),
        )

    fitting, early, six = matrix(20_000, 0), matrix(40, 505), matrix(6, 511, blind=True)
    check = Mock()
    scores = FitStudyScores(
        "v2", strategy, "lightgbm", fitting, early, six, settings=settings, check=check,
    )
    assert scores.shape == (6,) and np.isfinite(scores).all()
    # Calibrate each head from the same later sessions. No prediction outcome enters either fit.
    n = settings.research.calibration_sessions * 40
    calibration = matrix(n, 511)
    prediction = matrix(n + 6, 511, blind=True)
    binary = FitStudyScores(
        "v2", strategy, "lightgbm", fitting, early, prediction, settings=settings, check=check,
    )
    outcomes = np.resize(np.array([*classes, 2], dtype=np.int8), len(fitting.labels))
    validation = np.where(calibration.labels == 1, 2, calibration.returns_pct >= 0).astype(np.int8)
    np.testing.assert_array_equal(outcomes == 2, fitting.labels)
    np.testing.assert_array_equal(validation == 2, calibration.labels)
    calibrated = CalibrateStudyScores(
        "production", binary[:n], calibration.labels, binary[n:], check, settings.research,
    )
    if strategy is Strategy.D25:
        _, predict = FitD25LightGBM(TrainingSampleMatrix(fitting.features, outcomes), tree, 1, check)
        raw = predict(prediction.features)
    else:
        classifier = FitTomorrowClassifier(fitting.features, outcomes, tree, 1, check)
        raw = TomorrowTreeScores(classifier, prediction.features)
    assert raw.shape == (n + 6, 3)
    coefficients = FitOutcomeCalibration(raw[:n], validation, check)
    probabilities = CalibratedOutcomes(raw[n:], coefficients)
    assert probabilities.shape == (6, 3)
    np.testing.assert_allclose(probabilities.sum(axis=1), 1)
    for hits in (calibrated.probabilities, probabilities[:, 2]):
        assert hits.shape == (6,) and np.all((0 <= hits) & (hits <= 1))
        signals = tuple(
            StudySignal(str(i), Board.MAIN if i < 3 else Board.STAR, "sector", float(value), float(value), None)
            for i, value in enumerate(hits)
        )
        assert len(RankStudySignals(candidate, signals).selected) == 6


def test_binary_tree_rejects_class_labels_multicolumn_outputs_and_unregistered_industries(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    settings = StudySettingsFixture()
    fitting = _matrix(np.zeros(4, dtype=np.int32), 0)
    prediction = _matrix(np.zeros(6, dtype=np.int32), 510, blind=True)
    train = Mock()
    train.return_value.predict.return_value = np.zeros((6, 3))
    monkeypatch.setattr(study_trees.lgb, "train", train)
    malformed = replace(fitting, labels=np.array([0, 1, 2, 1], dtype=np.int8))
    with pytest.raises(StudyAlgorithmUnavailableError, match="study_unsettled_labels"):
        study_trees.TreeScores("lightgbm", malformed, prediction.features, Mock(), tree=settings.v2)
    threshold = replace(settings.v2, minimum_industry_training_rows=5)
    missing = study_trees.D25TreeScores("lightgbm", fitting, prediction, Mock(), tree=threshold)
    assert np.isnan(missing).all()
    train.assert_not_called()
    tree = replace(threshold, minimum_industry_training_rows=4, boosting_rounds=3, seed=17)
    with pytest.raises(StudyAlgorithmUnavailableError, match="study_scores_invalid"):
        study_trees.D25TreeScores("lightgbm", fitting, prediction, Mock(), tree=tree)
    assert train.call_args.args[0]["objective"] == "binary"
    assert train.call_args.args[0]["seed"] == 17 and train.call_args.kwargs["num_boost_round"] == 3


@pytest.mark.parametrize("minimum", [20_000, 5_000])
def test_training_cutoff_is_inclusive_but_needs_both_labels(minimum: int) -> None:
    keys = np.repeat(np.array([0, 1, 2, -1], dtype=np.int32), [minimum, minimum - 1, minimum, minimum])
    fitting = _matrix(keys, 0)
    decisions: list[tuple[int, int, str | None]] = []

    def collect(key: int, positions: NDArray[np.intp], reason: str | None) -> None:
        decisions.append((key, len(positions), reason))

    batches = StudyIndustryGroups(fitting, minimum, lambda: None, collect)
    key, rows = next(batches)
    assert key == 0 and len(rows) == minimum and not decisions
    assert not tuple(batches)
    assert decisions == [
        (0, minimum, None),
        (1, minimum - 1, "study_industry_training_rows_insufficient"),
        (2, minimum, "study_industry_single_class"),
    ]


@pytest.mark.parametrize("algorithm", ["lightgbm", "lightgbm_recent"])
def test_industry_present_only_in_fitting_still_gets_a_model(
    algorithm: str, monkeypatch: pytest.MonkeyPatch,
) -> None:
    fitting = _matrix(np.repeat(np.array([0, 1, 2], dtype=np.int32), 20_000), 0)
    early = _matrix(np.array([0, 0], dtype=np.int32), 6)
    blind = _matrix(np.array([1, -1, 2, 3, 1], dtype=np.int32), 12, blind=True)
    tree = Mock(side_effect=[np.empty(0), np.array([4.0, 3.0])])
    monkeypatch.setattr(study_trees, "TreeScores", tree)
    collect = Mock()
    scores = FitStudyScores(
        "v2", Strategy.D25, algorithm, fitting, early, blind, settings=StudySettingsFixture(), check=lambda: None, collect_industry=collect,
    )
    np.testing.assert_allclose(scores, [4, np.nan, np.nan, np.nan, 3])
    assert [len(call.args[2]) for call in tree.call_args_list] == [0, 2]
    assert [(call.args[0], call.args[2]) for call in collect.call_args_list] == [
        (0, None), (1, None), (2, "study_industry_single_class"),
    ]


def test_recent_lightgbm_halves_weight_per_250_market_sessions(monkeypatch: pytest.MonkeyPatch) -> None:
    fitting = _matrix(np.zeros(3, dtype=np.int32), 0)
    fitting.dates[:] = (3, 253, 503)
    dataset = Mock()
    monkeypatch.setattr(study_trees.lgb, "Dataset", dataset)
    monkeypatch.setattr(study_trees.lgb, "train", Mock())
    study_trees.TreeScores("lightgbm_recent", fitting, fitting.features[:0], lambda: None, tree=StudySettingsFixture().v2)
    weights = dataset.call_args.kwargs["weight"]
    np.testing.assert_allclose(weights / weights[0], [1, 2, 4])
    assert weights.mean() == pytest.approx(1.0)


def test_market_recency_trials_are_d25_only_and_keep_prior_registration_order() -> None:
    assert MARKET_RECENCY_ALGORITHMS == (
        "lightgbm_market", "lightgbm_recent_125_market", "lightgbm_recent_market", "lightgbm_recent_500_market",
    )
    assert StudyAlgorithms("v2", Strategy.D25) == (
        "lightgbm", "lightgbm_recent", "catboost", "lightgbm_market", "catboost_market",
        "lightgbm_recent_market", "lightgbm_recent_125_market", "lightgbm_recent_500_market",
    )
    assert not set(MARKET_RECENCY_ALGORITHMS).intersection(StudyAlgorithms("v2", Strategy.TOMORROW))
    assert not any(UsesStudyIndustryModels("v2", Strategy.D25, name) for name in MARKET_RECENCY_ALGORITHMS)


@pytest.mark.parametrize(("algorithm", "half_life"), (
    ("lightgbm_market", None), ("lightgbm_recent_125_market", 125),
    ("lightgbm_recent_market", 250), ("lightgbm_recent_500_market", 500),
))
def test_market_weights_stay_aligned_after_excluding_unknown_industries(
    algorithm: str, half_life: int | None, monkeypatch: pytest.MonkeyPatch,
) -> None:
    fitting = _matrix(np.array([0, 1, -1, 0], dtype=np.int32), 0)
    fitting.dates[:] = (3, 253, 420, 503)
    early = _matrix(np.array([0, 1], dtype=np.int32), 509)
    blind = _matrix(np.array([0, -1, 1], dtype=np.int32), 515, blind=True)
    dataset = Mock()
    train = Mock()
    train.return_value.predict.return_value = np.array([0.2, 0.4, 0.6])
    monkeypatch.setattr(study_trees.lgb, "Dataset", dataset)
    monkeypatch.setattr(study_trees.lgb, "train", train)
    scores = FitStudyScores("v2", Strategy.D25, algorithm, fitting, early, blind, settings=StudySettingsFixture(), check=lambda: None)
    np.testing.assert_allclose(scores, [0.2, np.nan, 0.6])
    np.testing.assert_array_equal(dataset.call_args.args[0][:, -1], [0, 1, 0])
    np.testing.assert_array_equal(dataset.call_args.kwargs["label"], [0, 1, 1])
    weights = dataset.call_args.kwargs["weight"]
    if half_life is None:
        assert weights is None
    else:
        np.testing.assert_allclose(weights / weights[0], [1, 2 ** (250 / half_life), 2 ** (500 / half_life)])
        assert weights.mean() == pytest.approx(1.0)


def test_market_fits_do_not_apply_per_industry_admission() -> None:
    assert not UsesStudyIndustryModels("v1", Strategy.D25, "logistic")
    assert not UsesStudyIndustryModels("v3", Strategy.D25, "lambdarank")
    assert not UsesStudyIndustryModels("v2", Strategy.D25, "lightgbm_market")
    assert not UsesStudyIndustryModels("v2", Strategy.TOMORROW, "lightgbm_recent")
    assert not UsesStudyIndustryModels("v5", Strategy.D25, "sequence_audit")
    assert UsesStudyIndustryModels("v2", Strategy.D25, "lightgbm")


def test_all_industries_denied_retains_fold_evidence_without_calibration(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    config = Path(__file__).resolve().parents[5] / "config"
    plan = LoadResearchPlan(config, config / "strategy.json")
    window = plan.study_windows("v2", Strategy.D25)[0]
    command = DailyStudyCommand("models", tmp_path, profiles=("v2",), window=window, evaluation_days=1, fit=True)
    settings = StudySettingsFixture()
    settings = replace(settings, v2=replace(settings.v2, minimum_industry_training_rows=2 * window))

    def days(dates: tuple[date, ...], *, lookback: int) -> Iterator[StudyDay]:
        for day in dates:
            point = HistoryTrainingPoint(day, 100, 100)
            rows = tuple(
                StudySecurity(str(600000 + index), Board.MAIN, (point,), industry, True, None, gain)
                for index, (industry, gain) in enumerate((("small", 0.0), ("single", 1.0), ("single", 2.0)))
            )
            yield StudyDay(day, rows, HistoryDayQualification(day, HistoryCoverage(3, 3, 3)))

    def population(day: StudyDay, candidate: StudyCandidate, *args: object, **kwargs: object) -> StudyPopulation:
        return StudyPopulation(tuple(StudyFeatureRow(row, (1.0,) * candidate.width, None) for row in day.rows), 0, ())

    source = Mock(spec=StudyHistory)
    source.calendar = tuple(date(2020, 1, 1) + timedelta(days=i) for i in range(1000))
    source.universe_size = 3
    source.snapshot_hash = "d" * 64
    source.industry_receipt = StudyIndustryReceipt("a" * 64, "b" * 64, None, 3, 0, None)
    source.days.side_effect = days
    monkeypatch.setattr(study_fit, "BuildStudyPopulation", population)
    monkeypatch.setattr(study_trees, "TreeScores", Mock(side_effect=AssertionError("unexpected fit")))
    monkeypatch.setattr(study_fit, "CalibrateStudyScores", Mock(side_effect=AssertionError("unexpected calibration")))
    capacity = 512 * 1024**2
    runner = StudyFitRunner(
        source, TrainingMemoryBudget(capacity), settings=settings, monotonic=lambda: 0.0, cpu_time=lambda: 0.0,
    )
    report = ExecuteDailyStudy(
        command, plan, source, runner, capacity_bytes=capacity, implementation_hash="e" * 64,
        diagnostics=None, cancel_requested=lambda: False, monotonic=lambda: 0.0,
    )
    assert not report.complete and report.gaps == ("study_family_incomplete",)
    result, = report.results
    assert result.unavailable == "study_industry_models_unavailable"
    assert result.metrics is None and result.inference is None and not result.passed
    assert result.industry_failure is not None and result.industry_failure.fold == 1
    assert result.industry_failure.industry_fits == (
        StudyIndustryFit("single", 2 * window, 2 * window, window, "study_industry_single_class"),
        StudyIndustryFit("small", window, 0, window, "study_industry_training_rows_insufficient"),
    )
    results = ProjectDailyStudy(report)["results"]
    assert isinstance(results, list)
    projected, = results
    assert projected["metrics"] is None and not projected["development_passed"]
    assert projected["industry_failure"] == {
        "fold": 1,
        "industry_fits": [
            {"industry": "single", "rows": 2 * window, "positive_rows": 2 * window, "dates": window,
             "fitted": False, "reason": "study_industry_single_class"},
            {"industry": "small", "rows": window, "positive_rows": 0, "dates": window,
             "fitted": False, "reason": "study_industry_training_rows_insufficient"},
        ],
    }


@pytest.mark.parametrize("missing_last_day", [False, True])
def test_only_fitted_industries_contribute_training_dates_and_prevalence(
    missing_last_day: bool, monkeypatch: pytest.MonkeyPatch,
) -> None:
    calendar = tuple(date(2020, 1, 1) + timedelta(days=i) for i in range(42))
    split = StudySplit(calendar[:5], calendar[10:11], calendar[16:36], calendar[41:])
    candidate = StudyCandidate("v2", PredictionTarget(Strategy.D25, 100), "lightgbm", 5, ())

    def days(dates: tuple[date, ...], *, lookback: int) -> Iterator[StudyDay]:
        for day in dates:
            point = HistoryTrainingPoint(day, 100, 100)
            count = 5_000 if day < split.fitting[-1] else 2
            if day == split.fitting[-1] and missing_last_day:
                count = 0
            rows = tuple(
                StudySecurity(str(600000 + index), Board.MAIN, (point,), "fitted", True, None, 2.0 * (index % 2))
                for index in range(count)
            ) + (StudySecurity("610000", Board.MAIN, (point,), "small", True, None, 2.0, resumed=True),)
            facts = HistoryCoverage(listed=len(rows), complete=len(rows), eligible=len(rows))
            yield StudyDay(day, rows, HistoryDayQualification(day, facts))

    def population(day: StudyDay, *args: object, **kwargs: object) -> StudyPopulation:
        return StudyPopulation(tuple(
            StudyFeatureRow(row, (float(int(row.code) % 2),) * candidate.width, None, valuation_restored=row.resumed)
            for row in day.rows
        ), 0, ())

    source = Mock(spec=StudyHistory)
    source.calendar = calendar
    source.universe_size = 5_001
    source.days.side_effect = days
    monkeypatch.setattr(study_fit, "BuildStudyPopulation", population)
    tree = Mock(side_effect=lambda algorithm, fitting, features, check, *, tree: features[:, 0].astype(np.float64))
    monkeypatch.setattr(study_trees, "TreeScores", tree)
    limit = 32 * 1024**2
    runner = StudyFitRunner(
        source, TrainingMemoryBudget(limit), settings=StudySettingsFixture(), monotonic=lambda: 0.0, cpu_time=lambda: 0.0,
    )
    result = runner.run(candidate, (split,), limit, lambda: None)
    tree.assert_called_once()
    assert result.industry_failure is None
    if missing_last_day:
        assert result.unavailable == "study_fitting_dates_incomplete"
        assert not result.forecasts and not result.receipts
        return
    assert result.unavailable is None
    receipt, = result.receipts
    assert receipt.industry_fits == (
        StudyIndustryFit("fitted", 20_002, 10_001, 5, None),
        StudyIndustryFit("small", 5, 5, 5, "study_industry_training_rows_insufficient"),
    )
    assert (receipt.training_rows, receipt.training_prevalence, receipt.training_dates) == (20_002, 0.5, 5)
    assert receipt.rows == 40
    assert [item.code for item in result.forecasts[0].signals] == ["600000", "600001"]
    day = next(days(split.evaluation, lookback=candidate.lookback))
    # This 42-day fixture now covers the V2 audit. Match both mocked returns to the actual price anchors.
    prior = tuple(HistoryTrainingPoint(d, 100, 100) for d in calendar[:-1])
    day = replace(day, rows=tuple(
        replace(row, history=(*prior, HistoryTrainingPoint(day.trade_date, 100 * (1 + int(row.code) % 2), 100)))
        for row in day.rows
    ))
    audit = runner.audit(day, candidate, lambda: None)
    assert audit.completed_history is not None and audit.completed_history.common_rows == 3
    assert replace(audit, completed_history=None) == StudyInputCoverage(
        3, 3, 0, None, 0, resumed=1, valuation_restored=1,
    )
