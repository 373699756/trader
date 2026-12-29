"""Formal seat metrics preserve missing evidence and use fixed turnover slots."""

from datetime import date, datetime, time
from zoneinfo import ZoneInfo

import pytest

from trader.recommendation.domain.market.models import Board
from trader.recommendation.domain.outcomes.target_outcome import TargetOutcome
from trader.training.domain.evaluation.frozen_baseline import BaselineDay, BaselineSeat
from trader.training.domain.evaluation.seat_performance import (
    BoardPerformance,
    MeasureSeatPerformance,
    MeasureSeatReturnOrder,
)

_DATES = tuple(date(2026, 1, day) for day in (9, 12, 13, 14, 15, 16))


def _day(index: int, *seats: BaselineSeat) -> BaselineDay:
    day = _DATES[index]
    return BaselineDay(
        day, "a" * 64, f"freeze-{index}", seats, None, None, None,
        datetime.combine(day, time(15), tzinfo=ZoneInfo("Asia/Shanghai")), "b" * 64,
    )


def test_order_preserves_frozen_ranks_and_compares_only_complete_sixes_on_the_same_day() -> None:
    falling = tuple(BaselineSeat(None, TargetOutcome.MISS, value) for value in (4, 3, 2, 1, 0, -1))
    rising = tuple(BaselineSeat(0.4, TargetOutcome.MISS, value) for value in (-3, -3, -2, -1, 0, 1))
    days = (
        _day(0, *falling), _day(1, *rising), _day(2), _day(3, *falling[:5]),
        _day(4, *falling[:5], BaselineSeat(0.5, TargetOutcome.PENDING, None)),
        _day(5, *falling[:5], BaselineSeat(0.5, TargetOutcome.MISS, None)),
    )
    result = MeasureSeatReturnOrder(days, frozenset(_DATES))
    assert result.dates == _DATES[:2]
    assert result.mean_return_by_rank_pct == (0.5, 0, 0, 0, 0, 0)
    assert result.top_three_mean_pct == result.top_minus_bottom_pp == pytest.approx(1 / 6)
    assert result.bottom_three_mean_pct == 0 and result.first_minus_last_pp == 0.5
    assert (result.earlier_higher, result.tied, result.later_higher) == (15, 1, 14)
    empty = MeasureSeatReturnOrder(days, frozenset(_DATES[2:]))
    assert empty.dates == empty.mean_return_by_rank_pct == ()
    assert empty.top_minus_bottom_pp is empty.first_minus_last_pp is None
    assert empty.earlier_higher == empty.tied == empty.later_higher == 0


def test_board_returns_exclude_pending_and_confirmed_suspension_with_no_price() -> None:
    day = _day(
        0,
        BaselineSeat(0.8, TargetOutcome.HIT, 6.0, Board.MAIN, "600001"),
        BaselineSeat(0.5, TargetOutcome.MISS, None, Board.MAIN, "600002"),
        BaselineSeat(0.2, TargetOutcome.PENDING, None, Board.MAIN, "600003"),
        BaselineSeat(0.0, TargetOutcome.MISS, -3.0, Board.STAR, "688001"),
    )
    result = MeasureSeatPerformance((day,), _DATES)
    assert result.boards == (
        BoardPerformance(Board.MAIN, 3, 2, 1, 1, 6.0),
        BoardPerformance(Board.CHINEXT, 0, 0, 0, 0, None),
        BoardPerformance(Board.STAR, 1, 1, 0, 1, -3.0),
    )
    assert result.turnover_pairs == 0 and result.turnover is None
    assert result.d25_return_count == 0 and result.d25_mean_returns_pct is None
    assert result.d25_mean_worst_close_return_pct is None and result.d25_worst_close_return_pct is None


def test_turnover_uses_entrants_across_adjacent_requests_and_stops_at_an_absent_freeze() -> None:
    first = BaselineSeat(0.5, TargetOutcome.PENDING, None, Board.MAIN, "600001")
    second = BaselineSeat(0.4, TargetOutcome.PENDING, None, Board.CHINEXT, "300001")
    third = BaselineSeat(0.3, TargetOutcome.PENDING, None, Board.STAR, "688001")
    days = (
        _day(0, first, second), _day(1, second, third),
        _day(3, first), _day(4), _day(5, first, second),
    )
    result = MeasureSeatPerformance(days, _DATES)
    # Friday to Monday adds one, the missing Tuesday breaks the chain, then zero and two entrants.
    assert result.turnover_pairs == 3
    assert result.turnover == pytest.approx(3 / 18)
    unchanged = MeasureSeatPerformance((_day(0, first, second), _day(1, second, first)), _DATES)
    assert unchanged.turnover_pairs == 1 and unchanged.turnover == 0


def test_d25_measures_each_complete_path_before_averaging_its_lowest_close() -> None:
    first = BaselineSeat(0.6, TargetOutcome.HIT, 2.0, Board.MAIN, "600001", (-6.0, 2.0, 4.0, 8.0))
    second = BaselineSeat(0.4, TargetOutcome.HIT, 5.0, Board.MAIN, "600002", (9.0, 6.0, 2.0, 3.0))
    pending = BaselineSeat(0.2, TargetOutcome.PENDING, None, Board.MAIN, "600003")
    result = MeasureSeatPerformance((_day(0, first), _day(1, second, pending)), _DATES)
    assert result.d25_return_count == 2
    assert result.d25_mean_returns_pct == (1.5, 4.0, 3.0, 5.5)
    assert result.d25_mean_worst_close_return_pct == -2.0
    assert result.d25_worst_close_return_pct == -6.0
    assert result.boards[0].mean_return_pct == 3.5


def test_missing_seat_identity_cannot_be_inferred_from_a_return() -> None:
    unknown = BaselineSeat(0.5, TargetOutcome.HIT, 5.0)
    result = MeasureSeatPerformance((_day(0), _day(1, unknown), _day(2)), _DATES)
    assert result.turnover_pairs == 0 and result.turnover is None
    assert all(board.selected == 0 for board in result.boards)
    assert result.d25_return_count == 0 and result.d25_mean_returns_pct is None


def test_inconsistent_calendars_or_duplicate_seats_are_invalid() -> None:
    for days, calendar in (
        ((_day(0), _day(0)), _DATES), ((_day(0),), _DATES[1:]), ((), _DATES[::-1]), ((), _DATES * 2),
    ):
        with pytest.raises(ValueError, match="seat_performance_dates_invalid"):
            MeasureSeatPerformance(days, calendar)
    seat = BaselineSeat(0.5, TargetOutcome.PENDING, None, Board.MAIN, "600001")
    with pytest.raises(ValueError, match="seat_performance_duplicate_code"):
        MeasureSeatPerformance((_day(0, seat, seat),), _DATES)
