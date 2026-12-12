"""Each rolling fold has a distinct prevalence baseline on its own mature sample."""

from dataclasses import replace
from datetime import date, timedelta

import pytest

from trader.recommendation.domain.market.models import Board
from trader.recommendation.domain.outcomes.prediction_target import PredictionTarget
from trader.recommendation.domain.publication.models import Strategy
from trader.training.domain.evaluation.study_metrics import MeasureCandidate
from trader.training.domain.evaluation.study_run import CalibrationReceipt, StudyRun
from trader.training.domain.evaluation.study_schedule import StudyCandidate, StudySplit
from trader.training.domain.evaluation.study_selection import StudyForecast, StudyRealization, StudySignal

_CANDIDATE = StudyCandidate("v2", PredictionTarget(Strategy.TOMORROW, 500), "tree", 750, ())
_CALENDAR = tuple(date(2026, 8, 1) + timedelta(days=i) for i in range(4))
_SPLITS = (StudySplit((), (), (), _CALENDAR[:2]), StudySplit((), (), (), _CALENDAR[3:]))
_COSTS = (0.002, 0.005, 0.01)


def _run() -> StudyRun:
    observations = []
    for position in (0, 1, 3):
        hit = position == 3
        code, board = ("688100", Board.STAR) if hit else ("600100", Board.MAIN)
        observations.append(StudyForecast(
            _CALENDAR[position],
            1 if hit else -1,
            (StudySignal(code, board, "A", 0.0, 0.7 if hit else 0.3, 0.0),),
            (StudyRealization(code, hit, 6 if hit else -2),),
            (code,),
            ((code, board, "A"),),
            (),
            (),
        ))
    return StudyRun(
        tuple(observations),
        (
            CalibrationReceipt("production", 1, 1, False, 20, 100, 20, 0.1),
            CalibrationReceipt("production", 1, 1, False, 20, 900, 20, 0.8),
        ),
    )


def test_prevalence_reference_uses_each_folds_training_prior_for_every_segment() -> None:
    run = _run()
    result = MeasureCandidate(_CANDIDATE, run, _CANDIDATE, None, _SPLITS, _CALENDAR, _COSTS)
    by_key = {(segment.dimension, segment.segment): segment.calibration for segment in result.segments}
    population = by_key["population", "all"]
    assert population.brier == pytest.approx(0.09)
    assert population.prevalence_brier == pytest.approx((0.01 + 0.01 + 0.04) / 3)
    assert by_key["regime", "-1"].prevalence_brier == pytest.approx(0.01)
    assert by_key["board", Board.STAR.value].prevalence_brier == pytest.approx(0.04)
    assert "brier_improvement_not_proven" in result.issues
    assert tuple(day.turnover for day in result.days) == (None, 0, None)
    assert result.days[0].net_excess_pct == pytest.approx((-0.2 / 6, -0.5 / 6, -1.0 / 6))
    changed = replace(run, receipts=(run.receipts[0], replace(run.receipts[1], training_prevalence=0.0)))
    revised = MeasureCandidate(_CANDIDATE, changed, _CANDIDATE, None, _SPLITS, _CALENDAR, _COSTS)
    assert next(item.calibration for item in revised.segments if item.segment == "-1") == by_key["regime", "-1"]


def test_invalid_predictions_do_not_inflate_coverage_or_the_reference_population() -> None:
    run = _run()
    first = run.forecasts[0]
    invalid = replace(first, signals=(replace(first.signals[0], probability=1.2),))
    changed = replace(run, forecasts=(invalid, *run.forecasts[1:]))
    result = MeasureCandidate(_CANDIDATE, changed, _CANDIDATE, None, _SPLITS, _CALENDAR, _COSTS)
    overall = next(item for item in result.segments if item.dimension == "population")
    assert (overall.expected, overall.covered, overall.calibration.count) == (3, 2, 2)
    assert overall.calibration.prevalence_brier == pytest.approx(0.025)
    assert result.days[0].model_unavailable.count == 1
    assert "population_or_board_coverage_below_95pct" in result.issues


def test_mismatched_fold_identity_or_invalid_prior_is_rejected() -> None:
    run = _run()
    invalid = replace(run.receipts[0], training_prevalence=float("nan"))
    for candidate in (
        replace(run, receipts=(invalid, run.receipts[1])),
        replace(run, receipts=run.receipts[:1]),
        replace(run, forecasts=tuple(reversed(run.forecasts))),
    ):
        with pytest.raises(ValueError, match="study_window_evidence_mismatch"):
            MeasureCandidate(_CANDIDATE, candidate, _CANDIDATE, None, _SPLITS, _CALENDAR, _COSTS)
