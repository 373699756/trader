"""Run the daily selection comparisons on a synthetic calendar with injected model scores."""

from collections.abc import Iterator
from datetime import date, timedelta
import json
from pathlib import Path
from unittest.mock import Mock

import numpy as np
from numpy.typing import NDArray
import pytest

from scripts.training.models import tomorrow_downside
from scripts.training.models import tomorrow_selection_study as study
from trader.download.domain.history_revision import HistoryTrainingPoint
from trader.recommendation.domain.market.models import Board
from trader.recommendation.domain.publication.models import Strategy
from trader.training.domain.evaluation.history_qualification import HistoryCoverage, HistoryDayQualification
from trader.training.domain.evaluation.study_inputs import StudyDay, StudySecurity
from trader.training.infra.memory_admission import TrainingMemoryBudget
from trader.training.infra.research.study_algorithms import StudyMatrix
from trader.training.infra.research.study_history import StudyHistory
from trader.training.infra.research_settings import LoadResearchPlan

_CONFIG = Path(__file__).resolve().parents[4] / "config"
_CALENDAR = tuple(date(2025, 3, 27) + timedelta(days=i) for i in range(-870, 29)) + tuple(
    date(2025, 5, 13) + timedelta(days=i) for i in range(206)
)
_GAINS = (-5.0, -4.99999999, None, None, 0.0, 0.0, 2.0, 5.0, 6.0, 7.0)
_COSTS = (0.002, 0.005, 0.01)


def test_registered_selection_windows_share_evaluation_and_preserve_the_terminal_interval() -> None:
    plan = LoadResearchPlan(_CONFIG, _CONFIG / "strategy.json")
    v2, v1 = study.SelectionTrials(_CALENDAR, plan, "v1-v2")
    v5, = study.SelectionTrials(_CALENDAR, plan, "v5")
    assert v2.split.fitting[-500:] == v1.split.fitting
    assert v2.split.fitting[-120:] == v5.split.fitting
    assert v1.candidate.local_rule == "rolling" and v2.candidate.change == "up_minus_down"
    assert v5.candidate.factors == ("breadth_open_return_pct",)
    for trial, size in ((v1, 500), (v2, 750), (v5, 120)):
        split = trial.split
        assert trial.control.window == trial.candidate.window == len(split.fitting) == size
        assert len(split.early) == len(split.calibration) == 20
        assert split.evaluation == _CALENDAR[-235:-205]
        for end, start in (
            (split.fitting[-1], split.early[0]), (split.early[-1], split.calibration[0]),
            (split.calibration[-1], split.evaluation[0]), (split.evaluation[-1], _CALENDAR[-200]),
        ):
            assert _CALENDAR.index(start) - _CALENDAR.index(end) == 6
    with pytest.raises(ValueError, match="outside_development_period"):
        study.SelectionTrials(_CALENDAR[:-1], plan, "v1-v2")


def _history(monkeypatch: pytest.MonkeyPatch, read: Mock) -> StudyHistory:
    def point(day: date, index: int) -> HistoryTrainingPoint:
        # One more missing feature on the first evaluation date changes all later score offsets.
        absent = index == 4 or (index == 5 and day == _CALENDAR[-235])
        return HistoryTrainingPoint(
            day, 100, 1_000_000, 100, 105, 95, 1000 + index, None if absent else 100,
            105, 95, 98 + 0.5 * index, 100, 1_000_000,
        )

    histories = tuple(tuple(point(day, i) for day in _CALENDAR) for i in range(len(_GAINS)))

    def days(source: StudyHistory, dates: tuple[date, ...], *, lookback: int) -> Iterator[StudyDay]:
        read(lookback)
        for day in dates:
            end = _CALENDAR.index(day) + 1
            rows = tuple(
                StudySecurity(
                    f"60000{i}" if i < 5 else f"68800{i}", Board.MAIN if i < 5 else Board.STAR,
                    histories[i][end - lookback - 1:end], "A", True, gain, None,
                    confirmed_suspended=i == 2,
                    company=(("financial_fraud_history", 1.0),) if i == 7 and day == _CALENDAR[-235] else (),
                )
                for i, gain in enumerate(_GAINS)
            )
            yield StudyDay(day, rows, HistoryDayQualification(day, HistoryCoverage(10, 10, 10), company_hash="a" * 64))

    def init(source: StudyHistory, *args: object, **kwargs: object) -> None:
        source.universe_size = len(_GAINS)
        source.calendar = _CALENDAR

    monkeypatch.setattr(StudyHistory, "__init__", init)
    monkeypatch.setattr(StudyHistory, "days", days)
    monkeypatch.setattr(StudyHistory, "check_publication", Mock())
    return study._History(_CONFIG, sqlite_policy=Mock(), cancel_requested=lambda: False)


@pytest.mark.parametrize("batch", ["v1-v2", "v5"])
def test_single_scan_aligns_targets_and_forecasts_without_training_models(
    batch: str, monkeypatch: pytest.MonkeyPatch,
) -> None:
    trials = study.SelectionTrials(_CALENDAR, LoadResearchPlan(_CONFIG, _CONFIG / "strategy.json"), batch)
    evidence = study._Observations(trials)
    calls = []

    def scores(
        profile: str, strategy: Strategy, algorithm: str, fitting: StudyMatrix, early: StudyMatrix,
        prediction: StudyMatrix, **kwargs: object,
    ) -> NDArray[np.float64]:
        assert strategy is Strategy.TOMORROW and algorithm in ("logistic", "lightgbm", "tcn")
        assert np.all(prediction.labels == -1) and np.isnan(prediction.returns_pct).all()
        for matrix in (fitting, early, prediction):
            assert not matrix.features.flags.writeable and not matrix.labels.flags.writeable
        split = next(t.split for t in trials if t.control.profile == profile)
        assert np.array_equal(fitting.dates, np.repeat([_CALENDAR.index(day) for day in split.fitting], 8))
        assert len(early.labels) == 20 * 8 and len(prediction.labels) == 50 * 9 - 1
        assert fitting.labels[:8].tolist() == [0, 0, 0, 0, 0, 1, 1, 1]
        calls.append(profile)
        if profile == "v5":
            assert prediction.sequences is not None
            assert prediction.features.shape[1] == 5 + len(calls)
            if len(calls) == 2:
                # Five of ten eligible stocks advance, including all pre-filter observations in the denominator.
                for matrix in (fitting, early, prediction):
                    np.testing.assert_allclose(matrix.features[:, 6], 50 * matrix.features[:, 0], atol=1e-6)
        return prediction.features[:, 0].astype(np.float64)

    def losses(
        profile: str, strategy: Strategy, algorithm: str, fitting: StudyMatrix, early: StudyMatrix,
        prediction: StudyMatrix, **kwargs: object,
    ) -> NDArray[np.float64]:
        assert profile == "v2" and algorithm == "lightgbm"
        # The suspended row is a target miss but has no comparable downside label.
        for matrix, size in ((fitting, 750), (early, 20)):
            assert np.array_equal(matrix.labels, np.tile([1, 0, 0, 0, 0, 0, 0], size))
            assert matrix.returns_pct[:2].tolist() == [-5.0, -5.0]
        assert np.all(prediction.labels == -1) and np.isnan(prediction.returns_pct).all()
        return -prediction.features[:, 0].astype(np.float64)

    monkeypatch.setattr(tomorrow_downside, "FitStudyScores", losses)
    read = Mock()
    source = _history(monkeypatch, read)
    runner = study.SelectionRunner(
        source, TrainingMemoryBudget(16 * 1024**2), monotonic=lambda: 0.0, cpu_time=lambda: 0.0,
        fit=scores, observe_population=evidence.capture, evaluate_before_filters=True,
    )
    reports = runner.compare(
        trials,
        evidence,
        _COSTS,
        8 * 1024**2,
        lambda: None,
        identity="synthetic",
        implementation=study._implementation(),
    )
    result = json.loads(json.dumps(reports, allow_nan=False))
    read.assert_called_once_with(21 if batch == "v1-v2" else 61)
    assert calls == (["v2", "v1"] if batch == "v1-v2" else ["v5", "v5"])
    assert evidence.admissions[0].vetoes == ("688007",)
    assert evidence.admissions[1].vetoes == ()
    for profile, arm in result.items():
        window = {"v1": 500, "v2": 750, "v5": 120}[profile]
        assert arm["partitions"]["fitting"]["matrix_rows"] == 8 * window
        assert arm["partitions"]["evaluation"]["matrix_rows"] == 269
        assert len(arm["comparison"]["daily"]) == 30
        for i, day in enumerate(arm["comparison"]["daily"]):
            assert day["eligible"] == 10 and day["common_rankable"] == (7 if i == 0 else 9)
            assert len(day["control"]["seats"]) == len(day["candidate"]["seats"]) == 6
            if i == 0:
                for name in ("control", "candidate"):
                    assert "688007" not in day[name]["seats"]
                    assert day[name]["full_population_gap"] == "prediction_incomplete"
    if batch == "v1-v2":
        first_view = evidence.scores[0]
        assert "688007" in dict(first_view.full) and "688007" not in dict(first_view.admitted.full)
        assert dict(first_view.full)["688006"] != dict(first_view.admitted.full)["688006"]
        assert result["v1"]["shared_matrix"] == result["v2"]["shared_matrix"]
        local, rolling = result["v1"]["training"]
        assert local["rolling_local_weights"] is None and len(evidence.spreads) == 60
        assert rolling["rolling_local_weights"] == pytest.approx([0.2, 0.2, 0.6])
        assert result["v2"]["downside"]["calibration"] == {"rows": 180, "known": 140, "losses": 20, "dates": 20}
        assert result["v2"]["downside"]["predicted_rows"] == 269
        first, second = result["v2"]["comparison"]["daily"][:2]
        assert first["candidate"]["seat_details"][0] == second["candidate"]["seat_details"][0]
