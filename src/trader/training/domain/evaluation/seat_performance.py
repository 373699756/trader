"""Board, turnover and closing-return summaries of formal fixed-seat selections."""

from dataclasses import dataclass
from datetime import date
from itertools import combinations
from statistics import fmean

from trader.recommendation.domain.market.models import Board
from trader.recommendation.domain.outcomes.target_outcome import TargetOutcome
from trader.training.domain.evaluation.frozen_baseline import BASELINE_SEATS, BaselineDay, BaselineSeat

_BOARDS = (Board.MAIN, Board.CHINEXT, Board.STAR)


@dataclass(frozen=True, slots=True)
class SeatReturnOrder:
    dates: tuple[date, ...]
    mean_return_by_rank_pct: tuple[float, ...]
    top_three_mean_pct: float | None
    bottom_three_mean_pct: float | None
    top_minus_bottom_pp: float | None
    first_minus_last_pp: float | None
    earlier_higher: int
    tied: int
    later_higher: int


def MeasureSeatReturnOrder(days: tuple[BaselineDay, ...], dates: frozenset[date]) -> SeatReturnOrder:
    """Compare all 15 pairs within each complete six, in saved rank order."""
    selected = tuple(day for day in days if day.trade_date in dates and day.six_priced)
    if not selected:
        return SeatReturnOrder((), (), None, None, None, None, 0, 0, 0)
    rows = tuple(
        tuple(seat.actual_return_pct for seat in day.seats if seat.actual_return_pct is not None)
        for day in selected
    )
    earlier_higher = tied = later_higher = 0
    for row in rows:
        for earlier, later in combinations(row, 2):
            if earlier > later:
                earlier_higher += 1
            elif earlier == later:
                tied += 1
            else:
                later_higher += 1
    means = tuple(fmean(column) for column in zip(*rows, strict=True))
    top, bottom = fmean(means[:3]), fmean(means[3:])
    return SeatReturnOrder(
        tuple(day.trade_date for day in selected), means, top, bottom, top - bottom, means[0] - means[-1],
        earlier_higher, tied, later_higher,
    )


@dataclass(frozen=True, slots=True)
class BoardPerformance:
    board: Board
    selected: int
    mature: int
    hits: int
    return_count: int
    mean_return_pct: float | None


@dataclass(frozen=True, slots=True)
class SeatPerformance:
    """D25 minima use T+2 through T+5 closing returns only. Intraday MAE remains unknown."""

    boards: tuple[BoardPerformance, ...]
    turnover_pairs: int
    turnover: float | None
    d25_return_count: int
    d25_mean_returns_pct: tuple[float, float, float, float] | None
    d25_mean_worst_close_return_pct: float | None
    d25_worst_close_return_pct: float | None


def MeasureSeatPerformance(days: tuple[BaselineDay, ...], calendar: tuple[date, ...]) -> SeatPerformance:
    """Use the original request calendar even when measuring a common subset of dates."""
    by_date = {day.trade_date: day for day in days}
    if calendar != tuple(sorted(set(calendar))) or len(by_date) != len(days) or not by_date.keys() <= set(calendar):
        raise ValueError("seat_performance_dates_invalid")
    seats = tuple(seat for day in days for seat in day.seats)
    if any(
        seat.board is not None and (not isinstance(seat.board, Board) or seat.board not in _BOARDS) for seat in seats
    ):
        raise ValueError("seat_performance_board_invalid")
    turnover_pairs, turnover = _turnover(by_date, calendar)
    paths = tuple(seat.d25_returns_pct for seat in seats if seat.d25_returns_pct is not None)
    minima = tuple(min(path) for path in paths)
    return SeatPerformance(
        boards=tuple(_board_performance(board, seats) for board in _BOARDS),
        turnover_pairs=turnover_pairs,
        turnover=turnover,
        d25_return_count=len(paths),
        d25_mean_returns_pct=(
            fmean(path[0] for path in paths), fmean(path[1] for path in paths),
            fmean(path[2] for path in paths), fmean(path[3] for path in paths),
        ) if paths else None,
        d25_mean_worst_close_return_pct=fmean(minima) if minima else None,
        d25_worst_close_return_pct=min(minima, default=None),
    )


def _board_performance(board: Board, seats: tuple[BaselineSeat, ...]) -> BoardPerformance:
    selected = tuple(seat for seat in seats if seat.board is board)
    returns = tuple(seat.actual_return_pct for seat in selected if seat.actual_return_pct is not None)
    return BoardPerformance(
        board=board,
        selected=len(selected),
        mature=sum(seat.outcome is not TargetOutcome.PENDING for seat in selected),
        hits=sum(seat.outcome is TargetOutcome.HIT for seat in selected),
        return_count=len(returns),
        mean_return_pct=fmean(returns) if returns else None,
    )


def _turnover(days: dict[date, BaselineDay], calendar: tuple[date, ...]) -> tuple[int, float | None]:
    # Match selection_experiment's entrant count per six slots. Only observed pairs have a predecessor.
    previous: frozenset[str] | None = None
    pairs = entrants = 0
    for trade_date in calendar:
        day = days.get(trade_date)
        if day is None:
            previous = None
            continue
        codes = tuple(seat.code for seat in day.seats if seat.code is not None)
        current = frozenset(codes)
        if len(current) != len(codes):
            raise ValueError("seat_performance_duplicate_code")
        if len(codes) != len(day.seats):
            previous = None
            continue
        if previous is not None:
            pairs += 1
            entrants += len(current - previous)
        previous = current
    return pairs, entrants / (pairs * BASELINE_SEATS) if pairs else None
