"""Base arithmetic reuse must preserve fresh full features and corrected facts."""

import threading
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import timedelta
from pathlib import Path

import pytest

from tests.helpers.recommendation.market_data import (
    FEATURE_WEIGHT_POLICY,
    LONG_POLICY,
    MARKET_REGIME_POLICY,
    NEWS_POLICY,
    NOW,
    TAIL_POLICY,
    BuildHistoryBars,
    BuildHistoryPriceBasis,
    BuildMarketQuote,
)
from trader.infra.cache import BoundedLruCache
from trader.infra.settings import LoadRuntimeSettings
from trader.recommendation.application.runtime.round_inputs import RoundInputs
from trader.recommendation.domain.market.history_metrics import BuildHistoryContext
from trader.recommendation.domain.publication.preview import PreviewContext
from trader.recommendation.infra.normalization import factor_history
from trader.recommendation.infra.normalization.feature_cross_section import (
    BuildCrossSectionFeatures,
    CrossSectionReferences,
)
from trader.recommendation.infra.normalization.features import FeatureBuilder


def _builder(cache=None):
    return FeatureBuilder(
        NEWS_POLICY, TAIL_POLICY, MARKET_REGIME_POLICY, LONG_POLICY, FEATURE_WEIGHT_POLICY, cache=cache
    )


def test_round_matches_exact_raw_inputs_only_and_rebuilds_observation(factor_cache, monkeypatch):
    quote = BuildMarketQuote()
    bars = BuildHistoryBars()
    summary = BuildHistoryContext(bars)
    basis = BuildHistoryPriceBasis(10.59, 10.59)
    first = _builder(factor_cache)
    second = _builder(factor_cache)
    calls = []
    original = second._raw_features

    def counted(*args):
        calls.append(args[0].code)
        return original(*args)

    monkeypatch.setattr(second, "_raw_features", counted)
    for changed_quote, changed_history, changed_basis, hit in (
        (quote, summary, basis, True),
        (replace(quote, data_version="corrected"), summary, basis, False),
        (replace(quote, price=13.0), summary, basis, False),
        (quote, replace(summary, profile=replace(summary.profile, median_amount_20d=10.0)), basis, False),
        (quote, summary, replace(basis, source_identity="revised"), False),
        (quote, summary, BuildHistoryPriceBasis(10.58, 10.59), False),
    ):
        calls.clear()
        handoff = RoundInputs(("v3", "v5"), lambda: 1.0).factors
        history = {quote.code: bars[-20:]}
        first.build(
            (quote,), history, NOW, history_summaries={quote.code: summary},
            history_price_bases={quote.code: basis}, round_factors=handoff,
        )
        options = {
            "history_summaries": {quote.code: changed_history},
            "history_price_bases": {quote.code: changed_basis},
        }
        later = NOW + timedelta(seconds=1)
        expected = _builder().build((changed_quote,), history, later, **options)
        got = second.build((changed_quote,), history, later, round_factors=handoff, **options)
        assert got == expected
        assert len(calls) == int(not hit)


def test_market_and_candidate_rounds_do_not_write_live_quotes_to_cross_round_cache(factor_cache):
    cycle = RoundInputs(("v1", "v2", "v3", "v5"), lambda: 1.0)
    assert cycle.factors is not None and cycle.candidate_factors is not None
    assert cycle.candidate_factors is not cycle.factors
    builder = _builder(factor_cache)
    quote = BuildMarketQuote()
    bars = BuildHistoryBars()
    history = {quote.code: bars[-20:]}
    options = {
        "history_summaries": {quote.code: BuildHistoryContext(bars)},
        "history_price_bases": {quote.code: BuildHistoryPriceBasis(10.59, 10.59)},
    }
    for factors, price in ((cycle.factors, 12.0), (cycle.candidate_factors, 11.9)):
        current = (replace(quote, price=price),)
        expected = _builder().build(current, history, NOW, **options)
        for _ in range(2):
            assert builder.build(current, history, NOW, round_factors=factors, **options) == expected
    assert not factor_cache.status().datasets.get("quote_factor_inputs")
    assert not factor_cache.status().datasets.get("market_cross_section")


def test_round_raw_factors_keep_windows_replays_and_next_round_independent(factor_cache, monkeypatch):
    quote = BuildMarketQuote()
    profiles = ("v1", "v2", "v3", "v5")
    handoff = RoundInputs(profiles, lambda: 1.0).factors
    calls = []
    original = FeatureBuilder._raw_features

    def counted(builder, *args):
        calls.append(builder)
        return original(builder, *args)

    monkeypatch.setattr(FeatureBuilder, "_raw_features", counted)
    extended = FeatureBuilder(
        NEWS_POLICY, TAIL_POLICY, MARKET_REGIME_POLICY, LONG_POLICY, FEATURE_WEIGHT_POLICY,
        model_momentum_horizons=(20, 40, 60, 120, 250), cache=factor_cache,
    )
    short = _builder(factor_cache)
    preview = PreviewContext("separate", NOW.date(), NOW)
    long_rows = extended.build((quote,), {}, NOW, round_factors=handoff)
    short_rows = short.build((quote,), {}, NOW, round_factors=handoff)
    assert "qfq_momentum_250d_skip5" in long_rows[0].values
    assert "qfq_momentum_250d_skip5" not in short_rows[0].values
    short.build((quote,), {}, NOW, round_factors=handoff, preview_context=preview)
    assert extended.build((quote,), {}, NOW, round_factors=handoff) == long_rows
    assert short.build((quote,), {}, NOW, round_factors=RoundInputs(profiles, lambda: 1.0).factors) == short_rows
    assert short.build((quote,), {}, NOW, round_factors=handoff) == short_rows
    assert calls == [extended, short, short, short]


@pytest.fixture
def factor_cache():
    policy = LoadRuntimeSettings(Path("config/runtime.json")).market_data.cache_policy
    return BoundedLruCache(policy, wall_clock=lambda: NOW)


@pytest.mark.parametrize(
    ("changes", "recomputes"),
    (
        ({"received_time": NOW + timedelta(seconds=1)}, False),
        ({"source_time": NOW + timedelta(seconds=1)}, False),
        ({"data_version": "corrected"}, False),
        ({"source": "fallback"}, False),
        ({"is_st": True, "cross_source_verified": False, "execution_restrictions": ("buy_blocked",)}, False),
        ({"speed": 3.0, "industry": "银行", "turnover_rate": 5.0}, False),
        ({"price": 12.1}, True),
        ({"high": 12.8}, True),
        ({"low": 11.0}, True),
        ({"pct_change": 6.0}, True),
        ({"amount": 100_000_000.0}, True),
        ({"amplitude": 8.0}, True),
        ({"volume": 2_000_000.0}, True),
        ({"exchange_limit_pct": 20.0}, True),
        ({"has_price_limit": False}, True),
        ({"source_time": NOW + timedelta(days=1)}, True),
    ),
)
def test_cached_full_features_match_uncached_after_quote_changes(factor_cache, monkeypatch, changes, recomputes):
    builder = _builder(factor_cache)
    original = builder._base_features
    calls = []

    def counted(*args):
        calls.append(args[0].code)
        return original(*args)

    monkeypatch.setattr(builder, "_base_features", counted)
    quote = replace(BuildMarketQuote(), volume=1_000_000.0)
    history = {quote.code: BuildHistoryBars()}
    bases = {quote.code: BuildHistoryPriceBasis(10.59, 10.59)}
    builder.build((quote,), history, NOW, history_price_bases=bases)
    changed = replace(quote, **changes)
    at = max(NOW + timedelta(seconds=1), changed.source_time)
    got = builder.build((changed,), history, at, history_price_bases=bases)
    expected = _builder().build((changed,), history, at, history_price_bases=bases)
    assert got == expected
    assert got[0].quote == changed
    assert got[0].observed_at == got[0].evidence[0].published_at == at
    assert len(calls) == 1 + recomputes


def test_history_corrections_and_policy_changes_invalidate_equal_quotes(factor_cache, monkeypatch):
    builder = _builder(factor_cache)
    quote = BuildMarketQuote()
    bars = BuildHistoryBars()
    context = BuildHistoryContext(bars)
    original = builder._base_features
    calls = []

    def counted(*args):
        calls.append(args[0].code)
        return original(*args)

    monkeypatch.setattr(builder, "_base_features", counted)
    builder._raw_features(quote, bars[-20:], context)
    corrected_context = replace(context, profile=replace(context.profile, median_amount_20d=50_000_000.0))
    assert builder._raw_features(quote, bars[-20:], corrected_context) == _builder()._raw_features(
        quote, bars[-20:], corrected_context
    )
    corrected_bars = (*bars[:-1], replace(bars[-1], high=100.0))
    corrected_context = BuildHistoryContext(corrected_bars)
    assert builder._raw_features(quote, corrected_bars[-20:], corrected_context) == _builder()._raw_features(
        quote, corrected_bars[-20:], corrected_context
    )
    assert len(calls) == 3
    policy = replace(FEATURE_WEIGHT_POLICY, trend_score={"ma20_60_position": 1.0, "ma_slope": 0.0})
    changed = FeatureBuilder(NEWS_POLICY, TAIL_POLICY, MARKET_REGIME_POLICY, LONG_POLICY, policy, cache=factor_cache)
    uncached = FeatureBuilder(NEWS_POLICY, TAIL_POLICY, MARKET_REGIME_POLICY, LONG_POLICY, policy)
    assert changed._raw_features(quote, bars[-20:], context) == uncached._raw_features(quote, bars[-20:], context)
    assert factor_cache.status().datasets["quote_factor_inputs"]["local_history"].entries == 2


def test_timestamp_updates_keep_one_bounded_entry_per_stock(factor_cache):
    builder = _builder(factor_cache)
    quote = BuildMarketQuote()
    bars = BuildHistoryBars()
    for tick in range(105):
        at = NOW + timedelta(seconds=tick)
        current = replace(quote, source_time=at, received_time=at, data_version=f"delivery:{tick}")
        assert builder._raw_features(current, bars) == _builder()._raw_features(current, bars)
    assert factor_cache.status().datasets["quote_factor_inputs"]["local_history"].entries == 1


@pytest.mark.parametrize("same_facts", (False, True))
def test_concurrent_input_join_rechecks_facts_and_keeps_newer_cache(factor_cache, monkeypatch, same_facts):
    builder = _builder(factor_cache)
    original = builder._base_features
    newer = replace(BuildMarketQuote(), source_time=NOW + timedelta(seconds=1), received_time=NOW + timedelta(seconds=1))
    older = replace(BuildMarketQuote(), price=newer.price if same_facts else 13.0)
    bars = BuildHistoryBars()
    entered, joined, release = threading.Event(), threading.Event(), threading.Event()
    calls = []

    def blocked(*args):
        calls.append(args[0].price)
        if len(calls) == 1:
            entered.set()
            assert release.wait(3)
        return original(*args)

    claim = factor_cache._claim_inflight

    def observed_claim(identity):
        result = claim(identity)
        if not result[1]:
            joined.set()
        return result

    monkeypatch.setattr(builder, "_base_features", blocked)
    monkeypatch.setattr(factor_cache, "_claim_inflight", observed_claim)
    with ThreadPoolExecutor(max_workers=2) as executor:
        owner = executor.submit(builder._raw_features, newer, bars)
        assert entered.wait(3)
        waiter = executor.submit(builder._raw_features, older, bars)
        try:
            assert joined.wait(3)
        finally:
            release.set()
        assert owner.result(3) == _builder()._raw_features(newer, bars)
        assert waiter.result(3) == _builder()._raw_features(older, bars)
    assert len(calls) == (1 if same_facts else 2)
    count = len(calls)
    assert builder._raw_features(newer, bars) == _builder()._raw_features(newer, bars)
    assert len(calls) == count


@pytest.mark.parametrize("published", (False, True))
def test_quote_changes_reuse_prepared_history_without_repeating_daily_statistics(factor_cache, monkeypatch, published):
    bars = BuildHistoryBars()
    context = BuildHistoryContext(bars) if published else None
    builder = _builder(factor_cache)
    calls = []
    original = factor_history.SummarizeHistoryMetrics

    def counted(history):
        calls.append(len(history))
        return original(history)

    monkeypatch.setattr(factor_history, "SummarizeHistoryMetrics", counted)
    for index in range(10):
        quote = replace(BuildMarketQuote(), price=12.0 + index / 10)
        got = builder._raw_features(quote, bars, context)
        assert got["ma20"] == sum(bar.close for bar in bars[-20:]) / 20
    assert len(calls) == (0 if published else 1)


def test_long_model_anchor_change_does_not_rebuild_common_base_factors(factor_cache, monkeypatch):
    bars = BuildHistoryBars()
    context = replace(BuildHistoryContext(bars), return_anchors=(*BuildHistoryContext(bars).return_anchors, (249, 8.0)))
    builder = FeatureBuilder(
        NEWS_POLICY,
        TAIL_POLICY,
        MARKET_REGIME_POLICY,
        LONG_POLICY,
        FEATURE_WEIGHT_POLICY,
        model_momentum_horizons=(20, 40, 60, 120, 250),
        cache=factor_cache,
    )
    first = builder._raw_features(BuildMarketQuote(), bars[-20:], context)

    def forbidden(*args):
        raise AssertionError("long model anchors must not invalidate the shared base")

    monkeypatch.setattr(builder, "_base_features", forbidden)
    corrected = replace(
        context, return_anchors=tuple((lag, 9.0 if lag == 249 else value) for lag, value in context.return_anchors)
    )
    second = builder._raw_features(BuildMarketQuote(), bars[-20:], corrected)
    assert first["return_20d"] == second["return_20d"]
    assert first != second


def test_unused_bar_fields_do_not_retain_raw_history_in_published_factor_cache(factor_cache, monkeypatch):
    bars = BuildHistoryBars()
    context = BuildHistoryContext(bars)
    builder = _builder(factor_cache)
    first = builder._raw_features(BuildMarketQuote(), bars[-20:], context)

    def forbidden(*args):
        raise AssertionError("unused raw metadata changed the numerical history inputs")

    monkeypatch.setattr(builder, "_base_features", forbidden)
    corrected = tuple(replace(bar, source="new-publication", open_price=bar.open_price + 1) for bar in bars[-20:])
    assert builder._raw_features(BuildMarketQuote(), corrected, context) == first
    # At this measured per-stock payload, all 5500 stocks fit the existing group budget.
    stats = factor_cache.status().datasets["quote_factor_inputs"]["local_history"]
    assert stats.estimated_bytes * 5500 < 51380224


def test_complete_market_base_factors_fit_existing_budget_and_reuse_every_stock(factor_cache, monkeypatch):
    bars = BuildHistoryBars()
    context = BuildHistoryContext(bars)
    builder = _builder(factor_cache)
    quotes = tuple(replace(BuildMarketQuote(str(600000 + index)), price=12.0 + index / 1000) for index in range(5500))
    raw = {quote.code: builder._raw_features(quote, bars[-20:], context) for quote in quotes}
    cold = factor_cache.status().datasets["quote_factor_inputs"]["local_history"]
    assert cold.entries == 5500
    assert cold.eviction == 0
    assert cold.estimated_bytes < 51380224

    def forbidden(*args):
        raise AssertionError("full-market warm traversal evicted an unchanged stock")

    monkeypatch.setattr(builder, "_base_features", forbidden)
    for quote in quotes:
        got = builder._raw_features(quote, bars[-20:], context)
        assert got["return_5d"] == context.return_pct(5, quote.price, NOW.date().isoformat())
    warm = factor_cache.status().datasets["quote_factor_inputs"]["local_history"]
    assert warm.entries == cold.entries
    assert warm.estimated_bytes == cold.estimated_bytes
    assert warm.eviction == 0
    for tick in range(4):
        BuildCrossSectionFeatures(quotes, raw, f"market:{tick}", CrossSectionReferences({}, {}), cache=factor_cache)
    status = factor_cache.status()
    populations = status.datasets["market_cross_section"]["local_factors"]
    factors = status.datasets["quote_factor_inputs"]["local_history"]
    assert populations.entries == 4
    assert populations.eviction == factors.eviction == 0
    assert factors.entries == 5500
    assert populations.estimated_bytes + factors.estimated_bytes < 51380224
