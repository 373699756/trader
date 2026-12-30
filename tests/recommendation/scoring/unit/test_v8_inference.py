"""Cross-section, input and retention checks independent of local runtime files."""

from dataclasses import replace
from datetime import date, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import numpy as np
import pytest

from tests.helpers.recommendation.market_data import BuildMarketQuote
from trader.recommendation.domain.market.quote_freshness import DEFAULT_QUOTE_SESSION_TIMES
from trader.recommendation.domain.v8 import V8_WINDOW, SelectV8Basket, V8Bar, V8LocalFinancial, V8Price, V8Score
from trader.recommendation.domain.v8_factors import BuildV8Features, PrepareV8Universe, _factors
from trader.recommendation.domain.v8_intraday import BuildV8LocalBars
from trader.recommendation.infra.v8_inference import RunV8Inference

_DAY = date(2026, 12, 28)


def _bar(index: int, offset: int = 0) -> V8Bar:
    price = 10 + index * 0.03 + offset * 0.05
    return V8Bar(
        trade_date=_DAY + timedelta(days=offset),
        ts_code=f"{600000 + index:06d}",
        open=price - 0.1,
        high=price + 0.5,
        low=price - 0.5,
        close=price,
        pre_close=price - 0.05,
        pct_chg=100 * 0.05 / (price - 0.05),
        vol=200 + index + offset,
        amount=(200 + index + offset) * price / 10,
        vwap=price,
        turnover_rate=1,
        turnover_rate_f=2,
        volume_ratio=1.5,
        pe_ttm=10 + index,
        pb=2,
        ps_ttm=3,
        net_mf_amount=index / 10,
        buy_sm_amount=2,
        buy_lg_amount=5,
        buy_elg_amount=1,
        industry=f"sector{index // 5}",
        float_market_cap=1000 + index,
    )


def _series(index: int) -> tuple[V8Bar, ...]:
    return tuple(_bar(index, offset) for offset in range(1 - V8_WINDOW, 1))


def test_v8_local_estimate_uses_only_visible_reports_prices_and_fresh_quotes(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("trader.recommendation.domain.v8_intraday.V8_UNIVERSE_SIZE", 1)
    monkeypatch.setattr("trader.recommendation.domain.v8_factors.V8_UNIVERSE_SIZE", 1)
    history = tuple(
        V8Price(b.trade_date, b.ts_code, b.open, b.high, b.low, b.close, b.vol, b.amount, b.vwap, b.turnover_rate)
        for b in _series(1)[:-1]
    )
    last = history[-1]
    now = datetime(2026, 12, 28, 11, 30, tzinfo=ZoneInfo("Asia/Shanghai"))
    quote = replace(
        BuildMarketQuote(last.ts_code), previous_close=last.close, price=10, open_price=9.9, high=11, low=9,
        volume=200_000, amount=2_000_000, turnover_rate=2, source_time=now, received_time=now,
    )

    report = V8LocalFinancial(last.ts_code, now - timedelta(days=15), 0.5, 5, -2.5)

    def estimate(rows=history, at=now, financial=report, closing=False, signal_codes=frozenset(), **updates):
        return BuildV8LocalBars(
            rows, (replace(quote, **updates),), ((last.ts_code, "C"),), observed=at,
            financials=(financial,), sessions=DEFAULT_QUOTE_SESSION_TIMES, max_age=120, closing=closing,
            signal_codes=signal_codes,
        )

    estimated = estimate()
    assert estimated[:-1] == history and estimated == estimate(at=now + timedelta(hours=1))
    row = estimated[-1]
    assert (row.trade_date, row.vol, row.amount, row.vwap, row.turnover_rate) == (_DAY, 4000, 4000, 10, 4)
    assert row.float_market_cap == pytest.approx(10_000)
    cutoff = now.replace(hour=15, minute=0)
    after = cutoff + timedelta(minutes=4)
    frozen = estimate(at=after, closing=True, source_time=cutoff, received_time=after)[-1]
    assert (frozen.vol, frozen.amount, frozen.turnover_rate) == (2000, 2000, 2)
    with monkeypatch.context() as scope:
        scope.setattr("trader.recommendation.domain.v8_intraday.V8_UNIVERSE_SIZE", 1000)
        args = dict(at=after, closing=True, source_time=cutoff, received_time=after)
        assert estimate(signal_codes=frozenset({last.ts_code}), **args)[-1] == frozen
        with pytest.raises(ValueError, match="v8_financial_coverage_short"):
            estimate(signal_codes=frozenset({last.ts_code, "600002"}), **args)
        with pytest.raises(ValueError, match="v8_financial_coverage_short"):
            estimate(**args)
    for stamp, received in ((now, after), (cutoff, cutoff), (after, cutoff)):
        with pytest.raises(ValueError, match="v8_close_coverage_short"):
            estimate(at=after, closing=True, source_time=stamp, received_time=received)
    universe = PrepareV8Universe(estimated, _DAY, frozenset({last.ts_code}))
    factors = _factors(universe)
    assert factors[0, -1, -7:] == pytest.approx([4, 4000 / 198, 20, 2, -2.5, 0, 0])
    changed = _factors((estimate(price=11),))
    np.testing.assert_array_equal(changed[:, :-1], factors[:, :-1])
    assert changed[0, -1, -2:] == pytest.approx([4000 / sum(b.amount for b in estimated[-5:]), 0.1])
    with pytest.raises(ValueError, match="v8_mixed_sources"):
        PrepareV8Universe((_series(1)[0], *estimated[1:]), _DAY, frozenset({last.ts_code}))
    with pytest.raises(ValueError, match="v8_intraday_coverage_short"):
        estimate(financial=replace(report, available_at=now - timedelta(days=6)))
    with pytest.raises(ValueError, match="v8_future_bar"):
        estimate(rows=estimated)
    with pytest.raises(ValueError, match="v8_intraday_window_closed"):
        estimate(at=now.replace(hour=15))
    with pytest.raises(ValueError, match="v8_intraday_coverage_short"):
        estimate(rows=history[1:])
    for updates in (
        {"source_time": now - timedelta(seconds=1)}, {"received_time": now + timedelta(seconds=1)},
        {"volume": 2000}, {"previous_close": 9}, {"is_st": True}, {"is_suspended": True},
    ):
        with pytest.raises(ValueError, match="v8_intraday_coverage_short"):
            estimate(**updates)


def test_v8_dynamic_pool_uses_eligible_current_caps_and_rejects_duplicate_days() -> None:
    bars = tuple(bar for index in range(1002) for bar in _series(index))
    eligible = frozenset(bar.ts_code for bar in bars if bar.ts_code != "601001")
    universe = PrepareV8Universe(bars, _DAY, eligible)
    assert len(universe) == 1000
    assert universe[0][-1].ts_code == "600001"
    assert universe[-1][-1].ts_code == "601000"
    with pytest.raises(ValueError, match="v8_misaligned_window"):
        PrepareV8Universe((*bars, bars[0]), _DAY, eligible)


def test_v8_normalization_keeps_time_steps_separate_and_uses_checkpoint_column_order() -> None:
    series = tuple(_series(index) for index in range(3))
    matrix = BuildV8Features(series)
    assert matrix.shape == (3, 8, 35)
    assert matrix.dtype == np.float32
    assert matrix[2, -1, 30] == pytest.approx(1 / 1.4826)
    assert matrix[0, -1, 30] == pytest.approx(-1 / 1.4826)
    assert np.all(matrix[:, :, 34] == 0)
    adjusted = replace(series[0][-1], close=10.2)
    updated = BuildV8Features(((*series[0][:-1], adjusted), *series[1:]))
    np.testing.assert_array_equal(updated[:, :-1], matrix[:, :-1])
    assert not np.array_equal(updated[:, -1], matrix[:, -1])


def test_v8_rejects_incomplete_inputs_and_unverified_weights(tmp_path: Path) -> None:
    eligible = frozenset({"600000"})
    with pytest.raises(ValueError, match="v8_future_bar"):
        PrepareV8Universe((_bar(0, 1),), _DAY, eligible)
    with pytest.raises(ValueError, match="v8_incomplete_factors"):
        PrepareV8Universe((replace(_bar(0), pb=float("nan")),), _DAY, eligible)
    with pytest.raises(ValueError, match="v8_universe_incomplete"):
        PrepareV8Universe(_series(0), _DAY, eligible)
    weights = tmp_path / "model.pt"
    with pytest.raises(ValueError, match="v8_weights_missing"):
        RunV8Inference(weights, (), _DAY, eligible, ())
    weights.write_bytes(b"not a valid model")
    with pytest.raises(ValueError, match="v8_weight_digest_mismatch"):
        RunV8Inference(weights, (), _DAY, eligible, ())


def test_v8_portfolio_filters_restricted_names_and_retains_only_top_fifty_or_stuck() -> None:
    restricted = tuple(V8Score(replace(_bar(index), pct_chg=10.0), 100.0) for index in (0, 1))
    scores = restricted + tuple(V8Score(_bar(index), -index) for index in range(2, 53))
    previous = ("600001", "600051", "600052", "600999")
    basket = SelectV8Basket(scores, frozenset(row.bar.ts_code for row in scores), previous)
    assert [(position.code, position.rank, position.reason) for position in basket.positions] == [
        ("600001", 0, "restricted_hold"),
        ("600051", 50, "retained_top50"),
        ("600002", 1, "new_entry"),
        ("600003", 2, "new_entry"),
        ("600005", 4, "new_entry"),
    ]
    assert all(position.weight == 0.2 for position in basket.positions)
    assert {(row.code, row.reason) for row in basket.exits} == {
        ("600052", "outside_top50"),
        ("600999", "ineligible"),
    }


def test_v8_ties_use_code_order_and_industry_cap_does_not_relax() -> None:
    scores = tuple(V8Score(_bar(index), 1.0) for index in reversed(range(5)))
    basket = SelectV8Basket(scores, frozenset(row.bar.ts_code for row in scores), ())
    assert [row.code for row in basket.positions] == ["600000", "600001", "600002"]
    assert all(row.weight == 1 / 3 for row in basket.positions)
