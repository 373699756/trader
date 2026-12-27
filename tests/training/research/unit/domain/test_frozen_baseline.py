"""Synthetic formal seats for the eight independent group C baselines."""

from datetime import date, datetime
from decimal import Decimal
from zoneinfo import ZoneInfo

import pytest

from trader.recommendation.domain.outcomes.target_outcome import TargetOutcome
from trader.recommendation.domain.outcomes.tomorrow_target import EvaluateTomorrowCloseGain
from trader.recommendation.domain.publication.models import RecommendationAction
from trader.training.domain.evaluation.baseline_downside import MeasureDownsideComparison
from trader.training.domain.evaluation.frozen_baseline import BASELINE_SEATS, BaselineDay, BaselineSeat, MeasureBaseline
from trader.training.domain.evaluation.probability_errors import MeasureProbabilityErrors, ProbabilityErrors


def _calendar(count: int) -> tuple[date, ...]:
    return tuple(date(2026, 1, day) for day in range(5, 5 + count))


def _day(
    number: int, *seats: BaselineSeat, inputs: int | None = None, outputs: int | None = None,
) -> BaselineDay:
    frozen = datetime(2026, 1, number, 15, tzinfo=ZoneInfo("Asia/Shanghai"))
    return BaselineDay(
        trade_date=frozen.date(), model_identity="a" * 64, record_version=f"freeze-{number}",
        seats=seats, model_inputs=inputs, model_outputs=outputs, quality=None,
        committed_at=frozen, payload_hash="b" * 64,
    )


def test_downside_control_takes_first_k_per_day_and_charges_only_retained_seats() -> None:
    dates = _calendar(2)
    first = BaselineSeat(
        0.9, TargetOutcome.MISS, -8.0, action=RecommendationAction.EXECUTABLE, downside_status="observe",
    )
    second = BaselineSeat(
        0.8, TargetOutcome.HIT, 6.0, action=RecommendationAction.OBSERVE, downside_status="pass",
    )
    third = BaselineSeat(
        0.7, TargetOutcome.MISS, -5.0, action=RecommendationAction.UNAVAILABLE, downside_status="pass",
    )
    days = (_day(5, first, second, third), _day(6, first))
    result = MeasureDownsideComparison(days, dates, strategy_common=frozenset(dates[:1]), all_common=frozenset())
    assert result.daily[0].pass_ranks == (2, 3) and result.daily[1].pass_ranks == ()
    assert result.observed.dates == dates and result.strategy_common.dates == dates[:1]
    assert result.all_common.groups is None
    groups = result.observed.groups
    assert groups and groups.downside_pass and groups.first_k
    original = groups.original.selected
    assert (original.selected, original.slots, original.losses_at_least_five_pct) == (4, 12, 3)
    kept, first_k = groups.downside_pass.selected, groups.first_k.selected
    assert kept.selected == first_k.selected == 2
    assert kept.mean_pct == 0.5 and first_k.mean_pct == -1
    assert kept.fixed_six_mean_pct == pytest.approx(1 / 12)
    assert kept.after_cost_mean_pct == pytest.approx((0.3, 0.0, -0.5))
    assert kept.fixed_six_after_cost_mean_pct == pytest.approx((0.6 / 12, 0.0, -1 / 12))
    assert kept.known_hits == kept.negative == kept.losses_at_least_five_pct == 1
    executable = groups.downside_pass.executable
    assert executable and executable.selected == 0 and executable.mean_pct is None
    assert executable.fixed_six_after_cost_mean_pct == (0, 0, 0)
    assert groups.first_k.executable and groups.first_k.executable.selected == 1
    assert groups.first_k.executable.mean_pct == -8


def test_missing_downside_prices_and_freezes_are_distinct_from_empty_seats() -> None:
    dates = _calendar(5)
    unknown = BaselineSeat(0.9, TargetOutcome.HIT, 5.0, action=RecommendationAction.EXECUTABLE)
    hit = BaselineSeat(0.8, TargetOutcome.HIT, 6.0, downside_status="pass")
    suspended = BaselineSeat(0.9, TargetOutcome.MISS, None, downside_status="pass")
    pending = BaselineSeat(0.7, TargetOutcome.PENDING, None, downside_status="observe")
    days = (_day(5, unknown, hit), _day(6, hit, suspended), _day(7, hit, pending), _day(8))
    result = MeasureDownsideComparison(days, dates, strategy_common=frozenset(), all_common=frozenset())
    assert [row.status for row in result.daily] == ["downside_unknown", "price_missing", "pending", "paired", "missing"]
    assert result.daily[0].unknown_ranks == (1,) and result.daily[0].pass_ranks == (2,)
    partial = result.daily[0].groups
    assert partial and partial.downside_pass is partial.first_k is None
    assert partial.original.selected.known_hits == 2
    no_price = result.daily[1].groups
    assert no_price and no_price.downside_pass and no_price.downside_pass.executable is None
    unpriced = no_price.downside_pass.selected
    assert unpriced.pending == 0 and unpriced.known_hits == unpriced.priced == 1
    assert unpriced.mean_pct is unpriced.fixed_six_after_cost_mean_pct is unpriced.negative is None
    assert result.daily[4].groups is None and result.observed.dates == dates[3:4]
    assert result.observed.groups and result.observed.groups.original.selected.fixed_six_mean_pct == 0


def test_historical_score_only_seats_count_for_outcomes_but_never_for_calibration() -> None:
    days = (_day(5, BaselineSeat(None, TargetOutcome.HIT, 6.0), BaselineSeat(0.0, TargetOutcome.MISS, -4.0)),)
    metrics = MeasureBaseline(days, _calendar(1))
    assert metrics.hits == 1 and metrics.mean_return_pct == 1.0
    assert metrics.hit_forecast.rows == 1 and metrics.seat_calibration == ProbabilityErrors(0.0, 0.0)
    assert metrics.daily[0].hit_forecast == metrics.hit_forecast
    assert metrics.hit_forecast.expected_hits == metrics.hit_forecast.actual_hits == 0
    assert metrics.hit_forecast.expected_minus_actual == 0


def test_known_empty_slots_and_missing_freezes_have_distinct_hit_bounds() -> None:
    empty = _day(5)
    complete = _day(6, BaselineSeat(1.0, TargetOutcome.HIT, 5.0), BaselineSeat(0.0, TargetOutcome.MISS, -1.0))
    partial = _day(7, BaselineSeat(0.8, TargetOutcome.HIT, 6.0), BaselineSeat(1.0, TargetOutcome.PENDING, None))
    metrics = MeasureBaseline((empty, complete, partial), _calendar(4))

    assert (metrics.requested_days, metrics.frozen_days, metrics.settled_days) == (4, 3, 2)
    assert (metrics.selected, metrics.pending, metrics.hits) == (4, 1, 2)
    assert (metrics.settled_day_hits, metrics.settled_day_seats) == (1, 2)
    assert BASELINE_SEATS == 6
    unknown_slots = metrics.pending + (metrics.requested_days - metrics.frozen_days) * BASELINE_SEATS
    assert (metrics.hits, metrics.hits + unknown_slots) == (2, 9)
    assert metrics.seat_calibration.brier == pytest.approx(0.04 / 3)
    assert metrics.seat_calibration.ece == pytest.approx(0.2 / 3)


def test_missing_close_is_pending_but_confirmed_suspension_is_a_miss_without_a_return() -> None:
    missing = EvaluateTomorrowCloseGain(Decimal("10"), None)
    suspended = EvaluateTomorrowCloseGain(Decimal("10"), None, confirmed_suspended=True)
    days = (_day(5, BaselineSeat(0.0, missing, None)), _day(6, BaselineSeat(1.0, suspended, None)))
    metrics = MeasureBaseline(days, _calendar(2))

    assert not days[0].complete and days[1].complete
    assert (metrics.hits, metrics.pending, metrics.settled_day_seats) == (0, 1, 1)
    assert metrics.seat_calibration == ProbabilityErrors(1.0, 1.0)
    assert metrics.hit_forecast.expected_minus_actual == 1
    assert metrics.return_count == metrics.negative_returns == metrics.losses_at_least_five_pct == 0
    assert metrics.mean_return_pct is None and metrics.worst_return_pct is None


def test_coverage_uses_all_recorded_inputs_and_risk_uses_only_observed_returns() -> None:
    days = (
        _day(5, BaselineSeat(0.2, TargetOutcome.MISS, -5.0), inputs=100, outputs=80),
        _day(6, BaselineSeat(0.3, TargetOutcome.MISS, -4.99), inputs=2, outputs=2),
        _day(7, BaselineSeat(0.4, TargetOutcome.MISS, 0.0)),
        _day(8, inputs=0, outputs=0),
    )
    metrics = MeasureBaseline(days, _calendar(5))
    assert (metrics.coverage_days, metrics.model_inputs, metrics.model_outputs) == (3, 102, 82)
    assert (metrics.return_count, metrics.negative_returns, metrics.losses_at_least_five_pct) == (3, 2, 1)
    assert metrics.mean_return_pct == pytest.approx(-3.33)
    assert metrics.worst_return_pct == -5.0


def test_empty_and_unsettled_seats_cannot_produce_calibration_or_coverage() -> None:
    metrics = MeasureBaseline((_day(5), _day(6, BaselineSeat(0.9, TargetOutcome.PENDING, None))), _calendar(2))
    assert metrics.seat_calibration == ProbabilityErrors(None, None)
    assert metrics.hit_forecast.rows == 0
    assert metrics.hit_forecast.expected_hits is metrics.hit_forecast.actual_hits is None
    assert metrics.hit_forecast.expected_minus_actual is None
    assert metrics.coverage_days == metrics.model_inputs == metrics.model_outputs == 0
    assert metrics.settled_days == 1 and metrics.settled_day_seats == 0


def test_ece_uses_ten_left_closed_bins_weighted_by_count_and_includes_one() -> None:
    observations = ((0.0, 1.0), (0.1, 1.0), (0.19, 0.0), (0.9, 1.0), (1.0, 0.0))
    errors = MeasureProbabilityErrors(observations)
    assert errors.ece == pytest.approx((1.0 + 0.71 + 0.9) / 5)
    assert errors.brier == pytest.approx((1.0 + 0.9**2 + 0.19**2 + 0.01 + 1.0) / 5)


@pytest.mark.parametrize("probability", [-0.0001, 1.0001, float("nan"), float("inf"), True])
def test_seat_probability_cannot_be_clamped_or_coerced(probability: float) -> None:
    with pytest.raises(ValueError, match="baseline_seat_probability"):
        BaselineSeat(probability, TargetOutcome.MISS, None)


def test_calibration_rejects_nonbinary_targets_and_unbounded_probabilities() -> None:
    for pair in ((0.5, 0.5), (float("nan"), 0.0), (-0.01, 0.0), (1.01, 1.0), (True, 0.0), (0.5, False)):
        with pytest.raises(ValueError, match="probability_observation_invalid"):
            MeasureProbabilityErrors((pair,))


def test_invalid_calendar_cannot_change_the_number_of_days() -> None:
    days = _calendar(2)
    for calendar in (days[::-1], days * 2, days[1:]):
        with pytest.raises(ValueError, match="baseline_evaluation_dates_invalid"):
            MeasureBaseline((_day(5),), calendar)


def test_precision_counts_top_ranks_and_breaks_miss_runs_at_unknown_dates() -> None:
    hit = BaselineSeat(0.5, TargetOutcome.HIT, 5.0)
    miss = BaselineSeat(0.5, TargetOutcome.MISS, 0.0)
    pending = BaselineSeat(0.2, TargetOutcome.PENDING, None)
    days = (
        _day(5, hit, miss, hit, hit), _day(6), _day(7, miss), _day(8, pending),
        _day(9), _day(11), _day(12, miss, miss, miss, hit), _day(13, hit, pending),
    )
    metrics = MeasureBaseline(days, _calendar(9))
    assert metrics.settled_days == 6 and metrics.settled_day_hits == 4
    assert (metrics.one_or_more_days, metrics.two_or_more_days) == (2, 1)
    assert (metrics.top_three_hits, metrics.first_hits) == (2, 1)
    assert metrics.longest_miss_streak == 2
    assert metrics.daily[5].unknown == 6 and metrics.daily[5].selected is None
    assert metrics.daily[-1].known_hits == metrics.daily[-1].unknown == 1
    comparable = MeasureBaseline(tuple(day for day in days if day.complete), _calendar(9), common_only=True)
    assert comparable.longest_miss_streak == 2 and comparable.requested_days == 6
    assert MeasureBaseline((), _calendar(9)).longest_miss_streak is None
    with pytest.raises(ValueError, match="baseline_evaluation_dates_invalid"):
        MeasureBaseline(days, _calendar(9), common_only=True)


def test_period_returns_require_four_consistent_observations() -> None:
    for periods in ((1.0, 1.0, 1.0, 2.0), (-101.0, 105.0, 0.0, 0.0), (1.0, 1.0, 1.0, float("inf"))):
        with pytest.raises(ValueError, match="period_returns_invalid"):
            BaselineSeat(0.1, TargetOutcome.HIT, 1.0, d25_returns_pct=periods)


def test_invalid_coverage_counts_or_seats_cannot_change_the_denominator() -> None:
    seat = BaselineSeat(0.0, TargetOutcome.MISS, 0.0)
    for inputs, outputs in ((1, None), (None, 1), (2, 3), (1, 0), (True, 1)):
        with pytest.raises(ValueError, match="baseline_model_counts_invalid"):
            _day(5, seat, inputs=inputs, outputs=outputs)
    with pytest.raises(ValueError, match="baseline_freeze_identity_invalid"):
        _day(5, *((seat,) * 7))
    with pytest.raises(ValueError, match="baseline_seat_return_invalid"):
        BaselineSeat(0.4, TargetOutcome.PENDING, 0.0)
    with pytest.raises(ValueError, match="baseline_evaluation_dates_invalid"):
        MeasureBaseline((_day(5), _day(5)), _calendar(2))
    with pytest.raises(ValueError, match="baseline_evaluation_dates_invalid"):
        MeasureBaseline((_day(5),), _calendar(0))
