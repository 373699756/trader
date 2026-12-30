from dataclasses import replace
from datetime import date, timedelta

import pytest

from trader.download.domain.history_revision import HistoryTrainingPoint, HistoryTrainingRow
from trader.recommendation.domain.market.history_alignment import AlignMarketSession, MarketDailyObservation
from trader.recommendation.domain.market.v5.features import CalculatePriceVolumeSequence, PriceVolumePoint
from trader.recommendation.domain.outcomes.prediction_target import PredictionTarget
from trader.recommendation.domain.publication.models import Strategy
from trader.training.infra.d25.v3.contracts import V3_D25_PROFILE
from trader.training.infra.history.aligned_training_rows import AlignTrainingFacts, AlignTrainingRows
from trader.training.infra.sample_builder import _finalize_sample_day, _PendingSample


def test_forward_valuation_preserves_dates_and_never_promotes_estimates_to_labels():
    first = date(2026, 10, 19)
    observed = AlignMarketSession(first, MarketDailyObservation(first, 10.0, 100.0), None)
    missing = AlignMarketSession(first + timedelta(days=1), None, observed)
    assert missing is not None
    assert (missing.close, missing.amount, missing.kind, missing.label_available) == (10.0, 0.0, "estimated", False)
    suspended = AlignMarketSession(
        first + timedelta(days=2),
        MarketDailyObservation(first + timedelta(days=2), None, None, kind="suspended"),
        missing,
    )
    assert suspended is not None and suspended.close == 10 and not suspended.label_available
    confirmed = AlignMarketSession(
        first + timedelta(days=2),
        MarketDailyObservation(first + timedelta(days=2), 10.0, 0.0, kind="suspended"),
        missing,
    )
    assert confirmed is not None and confirmed.label_available
    unconfirmed = AlignMarketSession(
        first + timedelta(days=1),
        MarketDailyObservation(first + timedelta(days=1), 99.0, 500.0, kind="estimated"),
        observed,
    )
    assert unconfirmed is not None and unconfirmed.close == 10 and not unconfirmed.label_available
    assert AlignMarketSession(first, None, None) is None
    assert (
        AlignMarketSession(
            first + timedelta(days=1), MarketDailyObservation(first + timedelta(days=1), -1.0, 1.0), observed
        )
        is None
    )


def test_training_alignment_does_not_compress_missing_stock_sessions():
    days = tuple(date(2026, 10, 19) + timedelta(days=n) for n in range(3))
    rows = tuple(
        HistoryTrainingRow(code, day, "main", "industry", HistoryTrainingPoint(day, 10.0 + n, 100.0), "complete")
        for n, day in enumerate(days)
        for code in ("600001", "600002")
        if not (n == 1 and code == "600001")
    )
    aligned = tuple(AlignTrainingRows(rows, days))
    stock = tuple(row for row in aligned if row.code == "600001")
    assert tuple(row.trade_date for row in stock) == days
    assert stock[1].cell_status == "unknown_missing"
    assert stock[1].point.qfq_close_price == 10
    assert stock[1].point.qfq_amount == 0
    assert stock[2].point.qfq_close_price == 12
    with pytest.raises(ValueError, match="source_day_missing"):
        tuple(AlignTrainingRows((rows[0], rows[-1]), days))


def test_v5_prefix_preserves_valuation_missing_sources_and_listing_boundaries():
    days = tuple(date(2026, 10, 19) + timedelta(days=n) for n in range(5))
    rows = tuple(
        HistoryTrainingRow(code, day, "main", None, HistoryTrainingPoint(day, 10.0, 50.0, 10.0, 11.0, 9.0, 5.0), "complete")
        for index, day in enumerate(days)
        for code in ("600001", "600002", "600003")
        if code != "600001" or index == 0
    )
    intervals = (("600003", days[0], days[1]),)
    expected = tuple(fact for fact in AlignTrainingFacts(rows, days, intervals) if fact.aligned.trade_date >= days[3])
    prefix = []
    actual = tuple(AlignTrainingFacts(
        rows, days, intervals, start=days[3], on_prefix_day=lambda day, count: prefix.append((day, count)),
    ))
    assert actual == expected
    assert prefix == [(days[0], 3), (days[1], 2), (days[2], 2)]
    assert actual[0].source is None and actual[0].aligned.point.qfq_close_price == 10.0
    with pytest.raises(ValueError, match="source_day_missing"):
        tuple(AlignTrainingFacts((r for r in rows if r.trade_date != days[1]), days, intervals, start=days[3]))


@pytest.mark.parametrize("last_close,last_volume", [(12.0, 5.0), (0.0, 5.0), (12.0, None)])
def test_v5_prefix_suspension_uses_only_the_latest_valid_session(last_close, last_volume):
    days = tuple(date(2026, 10, 19) + timedelta(days=n) for n in range(5))
    rows = (
        HistoryTrainingRow("600001", days[0], "main", None, HistoryTrainingPoint(days[0], 10, 50, 10, 11, 9, 5)),
        HistoryTrainingRow(
            "600001", days[1], "main", None,
            HistoryTrainingPoint(days[1], last_close, 50, 10, 12, 9, last_volume), "complete",
        ),
        HistoryTrainingRow("600001", days[2], "main", None, None, "supplier_marked_suspended"),
        HistoryTrainingRow("600001", days[3], "main", None, None, "unknown_missing"),
        HistoryTrainingRow("600001", days[4], "main", None, None, "supplier_marked_suspended"),
    )
    expected = tuple(AlignTrainingFacts(rows, days, ()))
    for offset in (1, 2, 3, 4):
        assert tuple(AlignTrainingFacts(rows, days, (), start=days[offset])) == expected[offset:]
    if last_close and last_volume is not None:
        assert expected[2].aligned.point.qfq_close_price == last_close
        assert expected[4].aligned.cell_status == "unknown_missing"
    else:
        assert all(fact.aligned.point is None for fact in expected[2:])


def test_v5_prefix_retains_order_and_duplicate_checks():
    first = date(2026, 10, 19)
    second = first + timedelta(days=1)
    start = second + timedelta(days=1)
    rows = tuple(
        HistoryTrainingRow("600001", day, "main", None, HistoryTrainingPoint(day, 10, 50, 10, 11, 9, 5))
        for day in (first, second)
    )
    with pytest.raises(ValueError, match="history_alignment_order_invalid"):
        tuple(AlignTrainingFacts(rows[::-1], (second, first), (), start=start))
    with pytest.raises(ValueError, match="history_alignment_duplicate_row"):
        tuple(AlignTrainingFacts((rows[0], *rows), (first, second), (), start=start))


def test_v5_zero_flow_session_has_a_real_position_in_the_sequence():
    days = tuple(date(2026, 1, 1) + timedelta(days=n) for n in range(61))
    points = tuple(
        PriceVolumePoint(day, 10, 10, 10, 10, 0 if n == 20 else 100, 0 if n == 20 else 1000)
        for n, day in enumerate(days)
    )
    sequence = CalculatePriceVolumeSequence("600001", points, expected_dates=days, source_identity="fixture")
    assert sequence.values[19 * 6 : 20 * 6] == (0, 0, 0, 0, 0, 0)
    assert len(sequence.values) == 360


def test_d25_class_labels_use_only_the_four_observed_closes_and_preserve_the_feature_population():
    first = _PendingSample(
        "600001", date(2026, 10, 19), 251, "main", "bank", 1000,
        (0.1, 0.1, 0.1, 0.2, 0.3, 0.4), 10.0, [10.0, 10.1, 10.1, 10.2],
    )
    second = replace(first, code="600002", future_d25_closes=[10.0, 10.1, 10.1, 10.0])
    third = replace(first, code="600003", future_d25_closes=[10.0, None, 10.1, 10.2])
    target = PredictionTarget(Strategy.D25, 100)
    samples = _finalize_sample_day((first, second, third), V3_D25_PROFILE, target)
    assert tuple(sample.d25_class for sample in samples) == (2, 1, None)
    complete = _finalize_sample_day(
        (first, second, replace(third, future_d25_closes=first.future_d25_closes)), V3_D25_PROFILE, target
    )
    assert tuple(sample.features for sample in samples) == tuple(sample.features for sample in complete)
