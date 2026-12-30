"""Training liquidity uses the same completed sessions as online scoring."""

from collections import deque
from dataclasses import replace
from datetime import date, timedelta
from unittest.mock import Mock

import pytest

from trader.download.domain.history_revision import HistoryTrainingPoint, HistoryTrainingRow
from trader.recommendation.domain.market.feature_contracts import CalculateProfileQfqAlpha, QfqPriceAnchors
from trader.recommendation.domain.market.history_metrics import BuildHistoryContext, DailyBar, PriceAdjustment
from trader.recommendation.domain.market.v5.features import PriceVolumePoint
from trader.recommendation.domain.outcomes.prediction_target import PredictionTarget
from trader.recommendation.domain.publication.models import Strategy
from trader.recommendation.infra.normalization.factor_history import BuildFactorHistory
from trader.training.infra.d25.v2.contracts import V2_D25_PROFILE, BuildV2D25Profile
from trader.training.infra.d25.v3.contracts import V3_D25_PROFILE
from trader.training.infra.d25.v5.contracts import V5_D25_PROFILE
from trader.training.infra.model_bundles.contracts import TrainedProfileContract
from trader.training.infra.sample_builder import _pending_sample, _SampleBuildState
from trader.training.infra.sample_index import SQLiteTrainingSampleIndex, TrainingSample


@pytest.mark.parametrize(
    "profile", (*(BuildV2D25Profile(sessions) for sessions in range(22, 37)), V3_D25_PROFILE, V5_D25_PROFILE),
    ids=lambda profile: f"{profile.profile_id}-{profile.history_sessions}",
)
def test_training_amount_excludes_signal_and_keeps_signal_price(profile: TrainedProfileContract) -> None:
    days = tuple(date(2025, 1, 1) + timedelta(days=i) for i in range(profile.history_sessions + 1))
    points = tuple(
        HistoryTrainingPoint(day, 100.0 + i, float(i + 1), 100.0 + i, 100.0 + i, 100.0 + i, 10.0, raw_close_price=100.0 + i)
        for i, day in enumerate(days)
    )
    points = (*points[:-1], replace(points[-1], qfq_amount=1_000_000.0))
    row = HistoryTrainingRow("600001", days[-1], "main", "capco:制造业", points[-1], "complete")
    sequence = (
        deque(
            PriceVolumePoint(
                point.trade_date, point.qfq_open, point.qfq_high, point.qfq_low,
                point.qfq_close_price, point.raw_volume, point.qfq_amount,
            )
            for point in points
        )
        if profile.algorithm == "tcn" else None
    )
    sample = _pending_sample(row, deque(points), len(days) - 1, frozenset(days), profile, sequence)
    bars = tuple(
        DailyBar(
            trade_date=point.trade_date.isoformat(), open_price=point.qfq_open,
            close=point.qfq_close_price, high=point.qfq_high, low=point.qfq_low,
            volume=point.raw_volume, amount=point.qfq_amount, pct_change=0.0,
            turnover_rate=None, adjustment=PriceAdjustment.QFQ, source="fixture",
        )
        for point in points
    )
    online = BuildFactorHistory(bars, None, days[-1].isoformat())
    assert sample is not None
    assert sample.trade_date == days[-1]
    assert sample.signal_d25_close == points[-1].qfq_close_price
    assert sample.average_amount_20d == pytest.approx(sum(range(len(days) - 20, len(days))) / 20.0)
    assert sample.average_amount_20d == online.average_amount_20d
    return_index = profile.raw_feature_manifest.names.index("qfq_return_1d")
    assert sample.features[return_index] == pytest.approx(points[-1].qfq_close_price / points[-2].qfq_close_price - 1.0)
    if profile.profile_id == "v2":
        for published in (bars, bars[:-1]):
            context = BuildHistoryContext(published)
            anchors = context.anchor_prices((1, 3, 5, *profile.momentum_horizons), days[-1].isoformat())
            alpha = CalculateProfileQfqAlpha(QfqPriceAnchors(bars[-1].close, anchors), profile.momentum_horizons)
            assert profile.raw_feature_manifest.bind(alpha).require_complete() == sample.features


@pytest.mark.parametrize("fault", ("missing_oldest_completed", "zero_completed_window", "zero_signal"))
def test_incomplete_completed_amount_window_and_nontrading_signal_are_rejected(fault: str) -> None:
    days = tuple(date(2025, 1, 1) + timedelta(days=i) for i in range(V3_D25_PROFILE.history_sessions + 1))
    points = [HistoryTrainingPoint(day, 100.0 + i, 1.0) for i, day in enumerate(days)]
    if fault == "missing_oldest_completed":
        points[-21] = replace(points[-21], qfq_amount=None)
    elif fault == "zero_completed_window":
        points[-21:-1] = [replace(point, qfq_amount=0.0) for point in points[-21:-1]]
    else:
        points[-1] = replace(points[-1], qfq_amount=0.0)
    row = HistoryTrainingRow("600001", days[-1], "main", "capco:制造业", points[-1], "complete")
    assert _pending_sample(
        row, deque(points), len(days) - 1, frozenset(days), V3_D25_PROFILE, None,
    ) is None


@pytest.mark.parametrize("profile", (V2_D25_PROFILE, V3_D25_PROFILE))
def test_only_full_pre_signal_history_participates_in_peer_features(profile: TrainedProfileContract) -> None:
    days = tuple(date(2025, 1, 1) + timedelta(days=i) for i in range(profile.history_sessions + 1))

    def samples(peer_missing: frozenset[int]) -> tuple[TrainingSample, ...]:
        index = Mock(spec=SQLiteTrainingSampleIndex)
        state = _SampleBuildState(
            index, profile, None, {day: i for i, day in enumerate(days)}, frozenset(days),
            frozenset(("600001", "600002")), PredictionTarget(Strategy.D25, 100),
        )
        for i, day in enumerate(days):
            for code, price in (("600001", 100.0), ("600002", 100.0 + i)):
                if code == "600002" and i in peer_missing:
                    continue
                point = HistoryTrainingPoint(day, price, 1_000.0, raw_close_price=price)
                state.accept(HistoryTrainingRow(code, day, "main", "A", point, "complete"))
        state.flush_matured(len(days) - 1, all_days=True)
        return tuple(sample for call in index.add_final.call_args_list for sample in call.args[0])

    alone = samples(frozenset(range(len(days))))
    assert len(alone) == 1 and alone[0].trade_date == days[-1]
    assert samples(frozenset((0,))) == samples(frozenset((5,))) == alone
    complete = samples(frozenset())
    assert tuple(sample.code for sample in complete) == ("600001", "600002")
    assert complete[0].features != alone[0].features
