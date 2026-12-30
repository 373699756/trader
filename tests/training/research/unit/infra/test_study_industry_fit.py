"""A sector's model and contribution to the fold prior depend only on fitting observations."""

from collections.abc import Iterator
from dataclasses import replace
from datetime import date, timedelta
from unittest.mock import Mock

import numpy as np
import pytest
from numpy.typing import NDArray

from trader.download.domain.history_revision import HistoryTrainingPoint
from trader.recommendation.domain.market.models import Board
from trader.recommendation.domain.outcomes.prediction_target import PredictionTarget
from trader.recommendation.domain.publication.models import Strategy
from trader.training.domain.evaluation.history_qualification import HistoryCoverage, HistoryDayQualification
from trader.training.domain.evaluation.study_inputs import StudyDay, StudySecurity
from trader.training.domain.evaluation.study_run import StudyIndustryFit, StudyInputCoverage
from trader.training.domain.evaluation.study_schedule import StudyCandidate, StudySplit
from trader.training.infra.memory_admission import TrainingMemoryBudget
from trader.training.infra.research import study_fit, study_trees
from trader.training.infra.research.study_algorithms import (
    MARKET_RECENCY_ALGORITHMS,
    StudyAlgorithms,
    StudyIndustryGroups,
    StudyMatrix,
    UsesStudyIndustryModels,
)
from trader.training.infra.research.study_features import StudyFeatureRow, StudyPopulation
from trader.training.infra.research.study_fit import StudyFitRunner
from trader.training.infra.research.study_history import StudyHistory
from trader.training.infra.research.study_scoring import FitStudyScores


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
        "v2", Strategy.D25, algorithm, fitting, early, blind, check=lambda: None, collect_industry=collect,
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
    study_trees.TreeScores("lightgbm_recent", fitting, fitting.features[:0], lambda: None)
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
    scores = FitStudyScores("v2", Strategy.D25, algorithm, fitting, early, blind, check=lambda: None)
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
    assert not UsesStudyIndustryModels("v5", Strategy.TOMORROW, "tcn")
    assert UsesStudyIndustryModels("v5", Strategy.D25, "tcn")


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
    tree = Mock(side_effect=lambda algorithm, fitting, features, check: features[:, 0].astype(np.float64))
    monkeypatch.setattr(study_trees, "TreeScores", tree)
    limit = 32 * 1024**2
    runner = StudyFitRunner(source, TrainingMemoryBudget(limit), monotonic=lambda: 0.0, cpu_time=lambda: 0.0)
    result = runner.run(candidate, (split,), limit, lambda: None)
    tree.assert_called_once()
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
