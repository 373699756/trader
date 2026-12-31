"""Verify locked seats, two costs and matched controls with deliberately shuffled settlements."""

from dataclasses import replace
from datetime import date
from unittest.mock import Mock

import numpy as np
import pytest

from trader.recommendation.domain.market.models import Board
from trader.recommendation.domain.outcomes.prediction_target import PredictionTarget
from trader.recommendation.domain.publication.models import RecommendationAction, Strategy
from trader.training.domain.evaluation.return_metrics import ReturnOutcomes
from trader.training.domain.evaluation.return_study import (
    RankReturnSignals,
    ReturnCandidate,
    ReturnRanking,
    ReturnSignal,
    SignalCutoff,
)
from trader.training.domain.evaluation.sequence_plan import SequenceReturnSettings
from trader.training.domain.evaluation.study_schedule import StudySplit
from trader.training.domain.evaluation.study_selection import StudyRealization
from trader.training.domain.probability_calibration import ProbabilityCalibration
from trader.training.infra.research.return_inputs import ReturnCoverage
from trader.training.infra.research.return_report import BuildReturnReport
from trader.training.infra.research.return_run import ReturnDayResult, ReturnStudy, ReturnTrial
from trader.training.infra.research.sequence_returns import SequenceReturnPrediction
from trader.training.infra.research.sequence_run import SequenceDayResult, SequenceRankings, SequenceStudy
from trader.training.infra.research.study_calibration import StudyCalibration

_DAY = date(2025, 7, 1)
_NEXT = date(2025, 7, 2)
_CODES = ("600001", "600002", "600003", "600004", "600005", "300001", "300002", "300003")
_TOMORROW = PredictionTarget(Strategy.TOMORROW, 500)
_D25 = PredictionTarget(Strategy.D25, 100)


def _ranking(day: date, size: int = 8, *, reverse: bool = False) -> ReturnRanking:
    return RankReturnSignals(day, tuple(
        ReturnSignal(
            code, Board.MAIN if index < 5 else Board.CHINEXT, index / 10,
            float(index if reverse else -index), RecommendationAction.OBSERVE,
        )
        for index, code in enumerate(_CODES[:size])
    ))


def _labels(target: PredictionTarget) -> ReturnOutcomes:
    returns = (5.0, -5.0, 0.0, 1.0, 100.0, -1.0, 6.0, 99.0)
    return ((_DAY, tuple(reversed(tuple(
        StudyRealization(code, value >= target.threshold_bps / 100, value)
        for code, value in zip(_CODES, returns, strict=True)
    )))),)


def _study(target: PredictionTarget, sizes: tuple[int, ...] = (8,)) -> ReturnStudy:
    dates = (_DAY, _NEXT)[:len(sizes)]
    candidate = ReturnCandidate("v2", target, "daily_return", 500, ("return_5d",))
    coverage = tuple(ReturnCoverage(
        day, SignalCutoff(day), False, _CODES, (), (), (), (), (), (), (), (), (), (),
    ) for day in dates)
    days = tuple(ReturnDayResult(
        _ranking(day, size), _ranking(day, size, reverse=True) if day == _DAY else None, None, None,
    ) for day, size in zip(dates, sizes, strict=True))
    calibration = StudyCalibration(np.ones(sum(sizes)), "production", -0.1, 1.0, False, 50)
    direct = ReturnTrial("direct", candidate.factors, "market", 42, 41, calibration, days, None)
    return ReturnStudy(
        candidate, StudySplit((), (), (), dates), coverage, (direct, replace(direct, model="split")),
    )


@pytest.mark.parametrize(("target", "hits"), ((_TOMORROW, 2), (_D25, 3)))
def test_shared_settlement_respects_board_limit_and_charges_each_return_once(
    target: PredictionTarget, hits: int,
) -> None:
    outcomes = Mock(side_effect=_labels)
    first, second = BuildReturnReport(_study(target), outcomes=outcomes, check=lambda: None)
    outcomes.assert_called_once_with(target)
    assert first.candidate == second.candidate
    assert (first.model, second.model, first.raw_slope, first.slope) == ("direct", "split", -0.1, 1.0)
    assert first.matched_original is not None and first.matched_original_days == 1
    assert first.matched_original.days[0].selected != first.candidate.days[0].selected
    day, = first.candidate.days
    assert day.selected == _CODES[:4] + _CODES[5:7]
    assert day.probabilities[0] == 0.0
    assert day.returns_pct == (5, -5, 0, 1, -1, 6)
    total = first.candidate.total
    assert (total.hits, total.pending, total.priced, total.negative, total.losses_at_least_five_pct) == (hits, 0, 6, 2, 1)
    assert total.hit_rate == hits / 6
    assert total.mean_pct == total.fixed_six_mean_pct == 1.0
    assert [cost.bps for cost in total.costs] == [20, 50]
    assert [cost.fixed_six_mean_pct for cost in total.costs] == pytest.approx([0.8, 0.5])


def test_empty_slots_have_no_cost_and_missing_reference_does_not_shorten_the_comparison() -> None:
    _, rows = _labels(_D25)[0]
    outcomes = ((_DAY, rows), (_NEXT, rows))
    first, _ = BuildReturnReport(_study(_D25, (5, 0)), outcomes=lambda _: outcomes, check=lambda: None)
    assert first.matched_original_days == 1 and first.matched_original is None
    total = first.candidate.total
    assert (total.universe, total.scored, total.selected, total.slots, total.empty_days) == (16, 5, 4, 12, 1)
    assert total.fixed_six_mean_pct == pytest.approx(1 / 12)
    assert total.costs[0].selected_mean_pct == pytest.approx(0.05)
    assert total.costs[0].fixed_six_mean_pct == pytest.approx((1 - 4 * 0.2) / 12)
    assert first.candidate.days[1].summary.costs[0].fixed_six_mean_pct == 0


def test_local_proxy_and_graded_ranking_do_not_create_original_controls() -> None:
    study = _study(_TOMORROW)
    base = study.trials[0]
    main = base.days[0].candidate
    proxy = _ranking(_DAY, reverse=True)
    linear = replace(base, model="linear", days=(ReturnDayResult(main, None, None, proxy),))
    v1 = replace(study, candidate=replace(study.candidate, profile="v1"), trials=(linear,))
    report, = BuildReturnReport(v1, outcomes=_labels, check=lambda: None)
    assert report.matched_local_proxy is not None and report.matched_local is report.matched_original is None
    assert report.matched_local_proxy.days[0].selected != report.candidate.days[0].selected
    ranked = replace(base, model="lambdarank_graded", days=(ReturnDayResult(main, None, None, None),))
    v3 = replace(study, candidate=replace(study.candidate, profile="v3"), trials=(ranked,))
    rank, = BuildReturnReport(v3, outcomes=_labels, check=lambda: None)
    assert rank.matched_original is None and rank.candidate == report.candidate


def test_grouping_requires_matched_pools_and_allows_wider_market_coverage() -> None:
    study = _study(_D25)
    sector = replace(study.trials[0], scope="industry", days=_study(_D25, (6,)).trials[0].days)
    common = replace(sector, scope="common_market")
    matched = replace(study, trials=(sector, common, *study.trials))
    reports = BuildReturnReport(matched, outcomes=_labels, check=lambda: None)
    assert [row.candidate.total.scored for row in reports] == [6, 6, 8, 8]
    assert all(row.candidate.total.universe == 8 for row in reports)
    mismatch = replace(common, days=_study(_D25, (7,)).trials[0].days)
    outcomes = Mock(side_effect=AssertionError("premature outcome read"))
    with pytest.raises(ValueError, match="ranking_mismatch"):
        BuildReturnReport(replace(matched, trials=(sector, mismatch, *study.trials)), outcomes=outcomes, check=lambda: None)
    outcomes.assert_not_called()


def test_suspended_miss_and_pending_seat_stay_locked_and_neither_contributes_a_zero_price() -> None:
    _, rows = _labels(_TOMORROW)[0]
    changed = tuple(
        StudyRealization(row.code, False if row.code == _CODES[0] else None, None)
        if row.code in {_CODES[0], _CODES[1]} else row for row in rows
    )
    first, _ = BuildReturnReport(_study(_TOMORROW), outcomes=lambda _: ((_DAY, changed),), check=lambda: None)
    assert first.candidate.days[0].selected[:2] == _CODES[:2]
    total = first.candidate.total
    assert (total.selected, total.priced, total.pending, total.hits) == (6, 4, 1, 1)
    assert total.hit_rate == 1 / 5 and total.known_mean_pct == 1.5
    assert total.mean_pct is total.fixed_six_mean_pct is None
    assert all(cost.selected_mean_pct is cost.fixed_six_mean_pct is None for cost in total.costs)
    assert total.costs[1].known_selected_mean_pct == 1.0


def test_incomplete_ranking_is_rejected_before_any_settlement_and_outcome_identity_is_checked() -> None:
    study = _study(_D25)
    first, second = study.trials
    outcomes = Mock(side_effect=AssertionError("premature outcome read"))
    with pytest.raises(ValueError, match="trial_mismatch"):
        BuildReturnReport(replace(study, trials=(first, replace(second, days=()))), outcomes=outcomes, check=lambda: None)
    outcomes.assert_not_called()
    _, rows = _labels(_D25)[0]
    for day, values in (
        (_NEXT, rows), (_DAY, rows[:-1]), (_DAY, (*rows, rows[0])),
        (_DAY, (replace(rows[0], hit=False), *rows[1:])),
    ):
        with pytest.raises(ValueError, match="return_outcome"):
            BuildReturnReport(study, outcomes=Mock(return_value=((day, values),)), check=lambda: None)


def test_v5_reports_four_same_pool_arms_without_inventing_an_original_ranking() -> None:
    static = _ranking(_DAY)
    lstm = _ranking(_DAY, reverse=True)
    predictions = tuple(
        SequenceReturnPrediction(
            _DAY, row.code, row.board, row.action, None, row.probability, row.order_value, -row.order_value,
            (), row.order_value, -row.order_value,
        )
        for row in static.signals
    )
    rankings = SequenceRankings(None, None, static, lstm, static, lstm)
    settings = SequenceReturnSettings(True, 1, 2, 1, 0.01, 1, 5, 2, ("return_1d",))
    study = SequenceStudy(
        _D25, settings, ("return_5d",), StudySplit((), (), (), (_DAY,)),
        (SequenceDayResult(_DAY, _CODES, predictions, rankings),),
        ProbabilityCalibration("fitted", 1.0, 0.0, 1.0, 20, 10, 0.5, False), 100, 80,
    )
    outcomes = Mock(side_effect=_labels)
    reports = BuildReturnReport(study, outcomes=outcomes, check=lambda: None)
    outcomes.assert_called_once_with(_D25)
    assert [row.model for row in reports] == ["static", "lstm", "static", "lstm"]
    assert [len(row.factors) for row in reports] == [1, 1, 2, 2]
    assert all(row.profile == "v5" and row.matched_original is None for row in reports)
    assert reports[0].candidate == reports[2].candidate
    assert reports[0].candidate.total.mean_pct != reports[1].candidate.total.mean_pct

    # A missing window removes a forecast, never the underlying security from the settlement roster.
    unscored = StudyRealization("600006", None, None)
    _, rows = _labels(_D25)[0]
    predictions = tuple(replace(row, missing_codes=(unscored.code,)) for row in predictions)
    day = SequenceDayResult(_DAY, (*_CODES, unscored.code), predictions, rankings)
    study = replace(study, days=(day,))
    complete = ((_DAY, (unscored, *rows)),)
    reports = BuildReturnReport(study, outcomes=lambda _: complete, check=lambda: None)
    assert all((report.candidate.total.universe, report.candidate.total.scored) == (9, 8) for report in reports)
    unrelated = replace(unscored, code="600007")
    for invalid in (rows, (*rows, unrelated), (*rows, unscored, unrelated)):
        with pytest.raises(ValueError, match="return_outcome_population_mismatch"):
            BuildReturnReport(study, outcomes=Mock(return_value=((_DAY, invalid),)), check=lambda: None)
