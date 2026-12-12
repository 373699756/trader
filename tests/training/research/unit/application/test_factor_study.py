"""Rolling screen evidence includes paired fixed seats and excludes per-stock material."""

import json
from dataclasses import replace
from datetime import date, timedelta

import pytest

from trader.download.domain.history_revision import HistoryTrainingPoint
from trader.recommendation.domain.market.models import Board
from trader.recommendation.domain.outcomes.prediction_target import (
    PredictionTarget,
    PredictionTargets,
    ProfilePredictionTargets,
)
from trader.recommendation.domain.publication.models import Strategy
from trader.training.application.factor_study import ExecuteFactorStudy
from trader.training.domain.evaluation.history_qualification import HistoryCoverage, HistoryDayQualification
from trader.training.domain.evaluation.study_inputs import StudyDay, StudySecurity
from trader.training.entrypoints.factor_study_projection import ProjectFactorStudy

_PROFILE = ProfilePredictionTargets(PredictionTarget(Strategy.TOMORROW, 500), PredictionTarget(Strategy.D25, 300))
_TARGETS = PredictionTargets(_PROFILE, _PROFILE, _PROFILE, _PROFILE)


def _day(offset: int) -> StudyDay:
    trade_date = date(2026, 8, 1) + timedelta(days=offset)
    rows = []
    for position in range(13):
        strength = (position + 1) / 14
        close = 11.0 if position == 12 else 10.0
        history = tuple(
            HistoryTrainingPoint(
                trade_date=trade_date - timedelta(days=lag),
                qfq_close_price=close / (1 + strength * lag / 100),
                qfq_amount=1_000_000,
                qfq_open=close,
                qfq_high=close + 1 - strength,
                qfq_low=close - strength,
                raw_volume=100.0 if lag else 100 * (1 + strength),
                raw_open=close,
                raw_high=close + 1 - strength,
                raw_low=close - strength,
                raw_close_price=close,
                raw_preclose=10.0,
            )
            for lag in reversed(range(11))
        )
        rows.append(StudySecurity(
            str(601101 + position),
            Board.MAIN,
            history,
            None,
            True,
            5.0 if position >= 8 else 0.0,
            3.0 if position < 4 else 0.0,
        ))
    return StudyDay(trade_date, tuple(rows), HistoryDayQualification(trade_date, HistoryCoverage(13, 13, 13)))


def _check() -> None:
    pass


def test_streaming_multibatch_screen_compares_add_remove_and_detects_cross_batch_redundancy() -> None:
    names = ("return_3d", "return_5d", "return_10d", "volume_to_5d_average", "return_1d", "close_location")
    days = (_day(index) for index in range(28))
    report = ExecuteFactorStudy(days, _TARGETS, names=names, check=_check)
    assert report.complete
    assert report.batches == (names[:4], names[4:])
    assert report.validation_dates == report.dates[25:]
    assert len(report.correlations) == 6
    assert all(pair.correlation == pytest.approx(1.0) and pair.days == 3 for pair in report.correlations)
    assert len(report.screens) == 2
    profiles, tomorrow = report.screens[0]
    assert profiles == ("v1", "v2", "v3", "v5")
    first = tomorrow.factors[0]
    assert first.observations == first.available == 12 * 28
    assert first.standardized == 12 * 3
    assert first.hit_rank_ic is not None and first.hit_rank_ic > 0
    assert first.directional_agreement == 1
    assert first.decision == "redundant" and first.preferred == "return_1d"
    assert first.addition.reference_seats == first.addition.alternative_seats == 12
    assert first.addition.hits_delta_per_day == 4 and first.removal.hits_delta_per_day == 0
    assert sum(bucket.mature for bucket in first.buckets) == 36
    assert tomorrow.combined.hits_delta_per_day == 4
    assert dict(tomorrow.family_removals)["momentum"].paired_days == 3
    d25 = report.screens[1][1].factors[0]
    assert d25.hit_rank_ic is not None and d25.hit_rank_ic < 0
    assert d25.directional_agreement == 1 and d25.addition.hits_delta_per_day == 0
    projection = ProjectFactorStudy(report)
    assert projection["production_admission"] is False
    encoded = json.dumps(projection, allow_nan=False)
    assert "601101" not in encoded and "raw_close_price" not in encoded


def test_embargo_and_unresolved_selected_labels_never_become_training_or_zero_hits() -> None:
    days = tuple(_day(index) for index in range(26))
    changed = tuple(
        replace(day, rows=tuple(replace(row, tomorrow_return_pct=None) for row in day.rows))
        if 20 <= index < 25 else day
        for index, day in enumerate(days)
    )
    original = ExecuteFactorStudy(iter(days), _TARGETS, names=("close_location",), check=_check)
    isolated = ExecuteFactorStudy(iter(changed), _TARGETS, names=("close_location",), check=_check)
    assert isolated == original
    immature = replace(days[-1], rows=tuple(replace(row, tomorrow_return_pct=None) for row in days[-1].rows))
    result = ExecuteFactorStudy((*days[:-1], immature), _TARGETS, names=("close_location",), check=_check)
    comparison = result.screens[0][1].factors[0].addition
    assert comparison.paired_days == 0 and comparison.pending_days == 1
    assert comparison.hits_delta_per_day is None
    assert not result.complete


def test_incomplete_optional_features_do_not_remove_the_price_population_or_manufacture_evidence() -> None:
    custom = replace(_TARGETS, v5=replace(_PROFILE, tomorrow=PredictionTarget(Strategy.TOMORROW, 800)))
    report = ExecuteFactorStudy(
        (_day(index) for index in range(27)), custom,
        names=("close_location", "industry_breadth", "limit_up_count_5d", "roe_pct"), check=_check,
    )
    assert not report.complete and len(report.screens) == 3
    assert report.screens[-1][0] == ("v5",)
    first, *missing = report.screens[0][1].factors
    assert first.addition.hits_delta_per_day == 4
    assert all(item.available == 0 and item.decision == "insufficient_evidence" for item in missing)
    assert all(item.hit_rank_ic is None and item.removal.hits_delta_per_day is None for item in missing)


def test_unlabeled_training_window_supplies_no_normalization_and_no_combined_result() -> None:
    def pending(day: StudyDay) -> StudyDay:
        return replace(day, rows=tuple(replace(row, tomorrow_return_pct=None) for row in day.rows))

    days = (pending(_day(i)) if i < 25 else _day(i) for i in range(27))
    result = ExecuteFactorStudy(days, _TARGETS, names=("close_location",), check=_check)
    tomorrow = result.screens[0][1]
    assert tomorrow.factors[0].standardized == 0
    assert tomorrow.combined.hits_delta_per_day is None
    assert result.screens[1][1].combined.paired_days == 2


def test_default_batch_short_input_name_validation_date_order_and_cancellation() -> None:
    result = ExecuteFactorStudy((), _TARGETS, names=(), check=_check)
    assert not result.complete and len(result.batches[0]) == 4
    assert result.screens[0][1].factors[0].addition.hits_delta_per_day is None
    with pytest.raises(ValueError, match="study_factor_names_invalid"):
        ExecuteFactorStudy((), _TARGETS, names=("close_location", "close_location"), check=_check)
    with pytest.raises(ValueError, match="study_factor_dates_invalid"):
        ExecuteFactorStudy((_day(2), _day(2)), _TARGETS, names=(), check=_check)

    def cancel() -> None:
        raise InterruptedError("cancelled")

    with pytest.raises(InterruptedError, match="cancelled"):
        ExecuteFactorStudy((_day(index) for index in range(100)), _TARGETS, names=(), check=cancel)
