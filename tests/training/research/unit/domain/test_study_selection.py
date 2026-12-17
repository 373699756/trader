"""Selection scores determine average ties. Future labels only enter evaluation."""

from dataclasses import replace
from datetime import date

import pytest

from trader.download.domain.history_revision import HistoryTrainingPoint
from trader.recommendation.domain.market.models import Board
from trader.recommendation.domain.outcomes.prediction_target import PredictionTarget
from trader.recommendation.domain.publication.models import Strategy
from trader.recommendation.domain.scoring.profile_identity import SCORING_PROFILE_IDS
from trader.training.domain.evaluation.history_qualification import HistoryCoverage, HistoryDayQualification
from trader.training.domain.evaluation.study_inputs import StudyDay, StudySecurity
from trader.training.domain.evaluation.study_schedule import StudyCandidate
from trader.training.domain.evaluation.study_selection import (
    EvaluateStudyDay,
    ObserveHeat,
    RankStudySignals,
    SelectStudySeats,
    StudyCount,
    StudyForecast,
    StudyRealization,
    StudySignal,
)

_DAY = date(2026, 8, 5)
_TOMORROW = PredictionTarget(Strategy.TOMORROW, 500)
_D25 = PredictionTarget(Strategy.D25, 100)
_V1 = StudyCandidate("v1", _TOMORROW, "logistic", 500, ())
_COSTS = (0.002, 0.005, 0.01)


def _forecast() -> StudyForecast:
    signals = tuple(
        StudySignal(
            str(601100 + index),
            Board.MAIN if index < 5 else Board.STAR,
            None,
            float(index >= 4),
            0 if index < 4 else 1,
            100.0 if index < 4 else 0.0,
        )
        for index in range(8)
    )
    return StudyForecast(
        _DAY,
        0,
        signals,
        tuple(StudyRealization(item.code, i < 4, 5.0 if i < 4 else -5.0) for i, item in enumerate(signals)),
        tuple(item.code for item in signals),
        tuple((item.code, item.board, item.industry) for item in signals),
        (),
        (),
    )


def test_deterministic_seats_board_cap_and_rank_ic_use_distinct_tie_rules() -> None:
    day = _forecast()
    ranking = RankStudySignals(_V1, tuple(reversed(day.signals)))
    assert ranking.selected == (*day.eligible[:4], *day.eligible[5:7])
    assert ranking.board_exclusions == (day.eligible[4],) and ranking.rank_exclusions == (day.eligible[7],)
    evaluated = EvaluateStudyDay(_V1, day, ranking, None, _COSTS, None, _V1)
    assert evaluated.selected == StudyCount(6, 4, 0)
    assert evaluated.rank_ic == pytest.approx(1.0)
    assert evaluated.severe_losses == 2 and evaluated.ndcg == 1.0
    assert evaluated.net_excess_pct == pytest.approx((10 / 6 - 0.2, 10 / 6 - 0.5, 10 / 6 - 1.0))
    assert evaluated.seat_probability == pytest.approx(2 / 6)
    constant = replace(day, signals=tuple(replace(signal, local_score=70.0) for signal in day.signals))
    tied = RankStudySignals(_V1, constant.signals)
    assert EvaluateStudyDay(_V1, constant, tied, None, _COSTS, None, _V1).rank_ic is None
    with pytest.raises(ValueError, match="study_eligible_population_invalid"):
        SelectStudySeats((("601001", Board.MAIN), ("601001", Board.MAIN)))


def test_d25_uses_raw_rank_for_v3_and_other_profiles_use_their_own_ranking_values() -> None:
    original = _forecast()
    day = replace(original, signals=tuple(replace(s, raw=1 - s.raw) for s in original.signals))
    for profile in SCORING_PROFILE_IDS:
        expected = 1 if profile in ("v1", "v3") else -1
        candidate = replace(_V1, profile=profile, target=_D25)
        ranking = RankStudySignals(candidate, day.signals)
        measured = EvaluateStudyDay(candidate, day, ranking, None, _COSTS, None, candidate)
        assert measured.rank_ic == pytest.approx(expected)
    probability = replace(_V1, local_rule="probability")
    alternate = RankStudySignals(probability, day.signals)
    compared = EvaluateStudyDay(probability, day, alternate, frozenset(day.eligible[:6]), _COSTS, day, _V1)
    assert compared.common_hits == 2 and compared.common_control_hits == 4
    assert compared.entrants == StudyCount(2, 0, 0)
    assert compared.replaced == StudyCount(2, 2, 0)
    assert compared.turnover == pytest.approx(2 / 6)


def test_resumption_and_new_coverage_are_measured_only_after_ranking() -> None:
    forecast = _forecast()
    outcomes = tuple(
        replace(item, resumed=True, hit=None, return_pct=None) if index == 0
        else replace(item, resumed_after_inferred=True) if index == 5 else item
        for index, item in enumerate(forecast.outcomes)
    )
    day = replace(forecast, outcomes=outcomes, valuation_restored=(outcomes[5].code,))
    control = replace(day, signals=tuple(item for item in day.signals if item.code != outcomes[5].code))
    ranking = RankStudySignals(_V1, day.signals)
    result = EvaluateStudyDay(_V1, day, ranking, None, _COSTS, control, _V1)
    assert ranking == RankStudySignals(_V1, forecast.signals)
    confirmed, inferred, restored, new = result.coverage_groups
    assert confirmed.selected.pending == 1 and confirmed.priced == confirmed.losses == 0
    for group in (inferred, restored, new):
        assert group.losses == group.priced == group.entrants == group.scored == 1
        assert group.selected == StudyCount(1, 0, 0) and group.replaced == 0


def test_missing_probability_cannot_supply_a_seat_and_pending_label_cannot_be_scored() -> None:
    forecast = _forecast()
    day = replace(
        forecast,
        signals=(replace(forecast.signals[0], probability=float("nan")), *forecast.signals[1:]),
        outcomes=(forecast.outcomes[0], StudyRealization(forecast.eligible[1], None, None), *forecast.outcomes[2:]),
    )
    ranking = RankStudySignals(_V1, day.signals)
    assert day.eligible[0] not in ranking.ordered and day.eligible[1] in ranking.selected
    result = EvaluateStudyDay(_V1, day, ranking, None, _COSTS, None, _V1)
    assert result.model_unavailable == StudyCount(1, 1, 0)
    assert result.selected.pending == 1 and result.rank_ic is None and result.ndcg is None
    assert result.benchmark_pct is None and result.net_excess_pct == ()
    with pytest.raises(ValueError, match="study_signal_population_mismatch"):
        EvaluateStudyDay(_V1, replace(day, missing_factors=(day.eligible[1],)), ranking, None, _COSTS, None, _V1)


def test_heat_groups_preserve_unknown_outcomes_and_strict_thresholds() -> None:
    def row(code: str, price: float, board: Board, realized: float | None) -> StudySecurity:
        point = HistoryTrainingPoint(
            _DAY, price, 1_000_000, raw_close_price=price, raw_preclose=10, raw_low=10, raw_high=12,
        )
        return StudySecurity(code, board, (point,), None, True, realized, 1.0)

    rows = (
        row("600100", 10.80, Board.MAIN, 5),
        row("600101", 10.81, Board.MAIN, None),
        row("300102", 11.60, Board.CHINEXT, 4),
        row("688103", 11.61, Board.STAR, 6),
    )
    day = StudyDay(_DAY, rows, HistoryDayQualification(_DAY, HistoryCoverage(4, 4, 4)))
    result = ObserveHeat(day, _TOMORROW, "B")
    assert result.before == StudyCount(4, 2, 1)
    assert result.rejected == StudyCount(2, 1, 1)
    assert result.retained == StudyCount(2, 1, 0)
    assert ObserveHeat(day, _TOMORROW, "F").retained == result.before
    assert ObserveHeat(day, _D25, "E").retained == StudyCount(4, 4, 0)
