from __future__ import annotations

from datetime import date
from fractions import Fraction

import pytest

from trader.training.domain.evaluation.company_replay import (
    CompanyReplayDay,
    CompanyReplayOutcome,
    CompanyReplaySelection,
    EvaluateCompanyReplay,
)

_FIRST = "600001"
_SECOND = "300002"


def test_binary_float_cannot_enter_the_exact_profit_gate() -> None:
    with pytest.raises(ValueError, match="horizons are invalid"):
        CompanyReplayOutcome(_FIRST, False, True, False, False, (0.002,))


def _day(
    day: int,
    baseline: tuple[str, ...],
    risk: tuple[str, ...],
    outcomes: tuple[CompanyReplayOutcome, ...],
) -> CompanyReplayDay:
    return CompanyReplayDay(
        date(2026, 7, day),
        (
            CompanyReplaySelection("baseline", baseline, baseline),
            CompanyReplaySelection("risk", risk, risk),
            CompanyReplaySelection("financial", baseline, ()),
            CompanyReplaySelection("combined", risk, ()),
        ),
        outcomes,
    )


def _outcome(code: str, excess: float) -> CompanyReplayOutcome:
    return CompanyReplayOutcome(code, False, True, False, False, (Fraction(str(excess)),))


def test_cash_days_count_in_six_slots_but_have_no_per_selection_mean() -> None:
    report = EvaluateCompanyReplay((
        _day(6, (_FIRST,), (_SECOND,), (_outcome(_FIRST, 0.062), _outcome(_SECOND, 0.052))),
        _day(7, (_FIRST, _SECOND), (_SECOND,), (_outcome(_FIRST, -0.01), _outcome(_SECOND, -0.016))),
        _day(8, (), (_FIRST,), (_outcome(_FIRST, 0.102),)),
        _day(9, (_SECOND,), (_SECOND,), (_outcome(_SECOND, -0.004),)),
    ))
    baseline = report.seats[0]
    assert baseline.seats == baseline.selected_return_count == 4
    assert baseline.empty_days == 1 and baseline.empty_slots == 20
    net_totals = (0.024, 0.012, -0.008)
    assert baseline.mean_six_slot_net_excess_returns == pytest.approx(tuple(total / 24 for total in net_totals))
    assert baseline.mean_selected_net_excess_returns == pytest.approx(tuple(total / 4 for total in net_totals))
    assert baseline.maximum_drawdowns == pytest.approx((0.036 / 6, 0.045 / 6, 0.060 / 6))
    assert baseline.turnover_pairs == 3 and baseline.turnover == pytest.approx(2 / 18)

    effect = report.effects[0]
    assert effect.paired_days == 4 and effect.selected_paired_days == 3
    assert effect.mean_six_slot_net_excess_delta == pytest.approx((0.102 / 24,) * 3)
    assert effect.mean_selected_net_excess_delta == pytest.approx((0.032 / 3 - 0.032 / 4,) * 3)
    assert report.effects[3].mean_selected_net_excess_delta == pytest.approx((0.0,) * 3)

    empty = next(item for item in report.seats if item.arm == "combined" and item.seat_group == "executable")
    assert empty.empty_days == empty.known_return_days == 4
    assert empty.empty_slots == 24 and empty.selected_return_count == 0
    assert empty.mean_six_slot_net_excess_returns == empty.maximum_drawdowns == (0.0, 0.0, 0.0)
    assert empty.mean_selected_net_excess_returns is None and empty.turnover == 0.0
    assert report.effects[-1].paired_days == 4 and report.effects[-1].selected_paired_days == 0
    assert report.effects[-1].mean_selected_net_excess_delta is None


def test_unknown_returns_break_the_drawdown_path_and_exclude_only_incomplete_pairs() -> None:
    report = EvaluateCompanyReplay((
        _day(6, (_FIRST,), (_FIRST,), (_outcome(_FIRST, 0.032),)),
        _day(7, (_FIRST, _SECOND), (_SECOND,), (_outcome(_SECOND, 0.4),)),
        _day(8, (_SECOND,), (_SECOND,), (_outcome(_SECOND, -0.028),)),
    ))
    baseline, risk = report.seats[:2]
    assert baseline.unknown_return_days == 1 and baseline.empty_days == 0
    assert baseline.seats == 4 and baseline.selected_return_count == 2
    assert baseline.mean_selected_net_excess_returns == pytest.approx((0.0, -0.003, -0.008))
    assert baseline.maximum_drawdowns is None and risk.maximum_drawdowns is not None
    assert baseline.turnover_pairs == 2 and baseline.turnover == pytest.approx(1 / 12)
    effect = report.effects[0]
    assert effect.paired_days == effect.selected_paired_days == 2
    assert effect.mean_six_slot_net_excess_delta == effect.mean_selected_net_excess_delta == (0.0, 0.0, 0.0)


def test_failed_entry_stays_in_the_denominator_and_d25_exit_valuation_pays_cost_once() -> None:
    blocked = CompanyReplayOutcome(_FIRST, False, False, None, None, None)
    held = CompanyReplayOutcome(_SECOND, True, True, True, False, tuple(Fraction(i, 100) for i in range(1, 5)))
    report = EvaluateCompanyReplay((_day(6, (_FIRST, _SECOND), (_SECOND,), (blocked, held)),))
    baseline = report.seats[0]
    assert baseline.untradable_entries == baseline.untradable_exits == 1
    assert baseline.selected_return_count == 2 and baseline.known_return_days == 1
    assert baseline.mean_six_slot_net_excess_returns == pytest.approx((0.023 / 6, 0.02 / 6, 0.015 / 6))
    assert baseline.mean_selected_net_excess_returns == pytest.approx((0.023 / 2, 0.02 / 2, 0.015 / 2))
    assert report.effects[0].mean_six_slot_net_excess_delta == (0.0, 0.0, 0.0)
