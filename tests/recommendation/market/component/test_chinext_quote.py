"""Keep board routing, flat-price inference and limit features consistent for 302 securities."""

from dataclasses import replace
from datetime import datetime
from pathlib import Path

import pytest

from trader.infra.market_data.observations import SourceObservation
from trader.recommendation.domain.candidate.filters import BoardForCode
from trader.recommendation.domain.market.models import Board
from trader.recommendation.infra.market_data.market_cache_identity import SelectHistoryPopulationCodes
from trader.recommendation.infra.normalization.columnar_merge import (
    CompleteRealtimeNormalization,
    TryMergeCompleteRealtime,
    TryNormalizeCompleteRealtimeRows,
)
from trader.recommendation.infra.normalization.features import FeatureBuilder
from trader.recommendation.infra.normalization.quote import InferOnePriceLimit
from trader.recommendation.infra.settings.loading import LoadStrategySettings


@pytest.mark.parametrize(("change", "locked"), ((10.0, False), (-19.49, False), (19.5, True), (-19.5, True)))
def test_302_board_matches_scalar_and_columnar_limits_and_history(change: float, locked: bool) -> None:
    now = datetime.fromisoformat("2026-12-15T10:00:00+08:00")
    code = "302132"
    assert BoardForCode(code) is Board.CHINEXT
    assert BoardForCode("303132") is Board.UNSUPPORTED
    price = 100.0 + change
    assert InferOnePriceLimit(code, price, price, price, change) is locked
    row = {
        "name": "测试股份", "amount": 300_000_000.0, "industry": "工业",
        "code": code, "price": price, "previous_close": 100.0, "open_price": price,
        "high": price, "low": price, "pct_change": change, "change_5m": 0.0, "speed": 0.0,
        "volume_ratio": 1.4, "turnover_rate": 2.0, "volume": 30_000_000.0, "amplitude": 0.0,
        "market_cap": 20_000_000_000.0,
    }
    observations: list[SourceObservation] = []
    for source in ("sina", "tencent_market"):
        batch = TryNormalizeCompleteRealtimeRows(
            (row,), CompleteRealtimeNormalization(source, now, now, now, source),
        )
        assert batch is not None and batch[0].fields["is_one_price_limit"] is locked
        observations.extend(batch)
    merged = TryMergeCompleteRealtime(observations)
    assert merged is not None
    quote, = merged.quotes
    assert quote.board is Board.CHINEXT and quote.is_one_price_limit is locked
    population = (replace(quote, code="688001"), quote, replace(quote, code="600001"), replace(quote, code="303132"))
    assert SelectHistoryPopulationCodes(population) == ("600001", code, "688001")

    settings = LoadStrategySettings(Path(__file__).resolve().parents[4] / "config" / "strategy.json")
    builder = FeatureBuilder(
        settings.news_signal, settings.tomorrow_tail_signal, settings.market_regime,
        settings.long_research, settings.feature_component_weights,
    )
    feature, = builder.build((quote,), {}, now)
    assert feature.values["limit_proximity"] == pytest.approx(abs(change) / 20)
