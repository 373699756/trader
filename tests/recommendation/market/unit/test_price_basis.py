"""Raw quotes and frozen adjusted history require an observed paired price coordinate."""

import math
from dataclasses import replace
from datetime import date, timedelta
from statistics import pstdev
from unittest.mock import Mock

import pytest

from tests.helpers.recommendation.market.candidate_history_tail import NOW, HistoryInput
from tests.helpers.recommendation.market_data import (
    AFTERNOON,
    FEATURE_WEIGHT_POLICY,
    LONG_POLICY,
    MARKET_REGIME_POLICY,
    NEWS_POLICY,
    TAIL_POLICY,
    BuildHistoryPriceBasis,
    BuildMarketQuote,
    BuildTailMinuteBars,
)
from tests.helpers.recommendation.publication.shared_history_projection import BuildHistoryProjectionCache
from trader.download.domain.published_history import PublishedHistoryCell, PublishedHistoryWindow
from trader.infra.cache import BoundedLruCache
from trader.infra.settings import LoadRuntimeSettings
from trader.recommendation.application.ports.scoring import TomorrowNativeInput
from trader.recommendation.application.runtime.round_inputs import RoundFactors
from trader.recommendation.application.tomorrow.v3.plan import V3_TOMORROW_PLAN
from trader.recommendation.domain.market.history_metrics import (
    BuildHistoryContext,
    DailyBar,
    HistorySessionKind,
    PriceAdjustment,
)
from trader.recommendation.domain.market.price_basis import (
    HistoryPriceAnchor,
    HistoryPriceBasis,
    ResolveHistoryPriceScale,
)
from trader.recommendation.domain.market.v3.tomorrow_features import V3_SIGNAL_KEYS
from trader.recommendation.domain.publication.preview import PreviewContext
from trader.recommendation.infra.market_data.aligned_history_bars import BuildAlignedHistoryBars
from trader.recommendation.infra.market_data.candidate_quote_cache import QuoteCache, QuoteCacheDependencies
from trader.recommendation.infra.market_data.gateway import MarketDataGateway
from trader.recommendation.infra.market_data.published_references import PublishedReferences
from trader.recommendation.infra.normalization.features import FeatureBuilder
from trader.recommendation.infra.normalization.history_price_basis import RebaseHistoryPrices
from trader.recommendation.infra.persistence.replay_native import DecodeReplayNative, EncodeReplayNative
from trader.recommendation.infra.settings.loading import LoadStrategySettings


def _builder(cache=None):
    return FeatureBuilder(NEWS_POLICY, TAIL_POLICY, MARKET_REGIME_POLICY, LONG_POLICY, FEATURE_WEIGHT_POLICY, cache=cache)


def _bars():
    return tuple(DailyBar(
        (AFTERNOON.date() - timedelta(days=61-index)).isoformat(),
        10, 10, 10.2, 9.8, 1_000_000, 100_000_000, 0,
        adjustment=PriceAdjustment.QFQ, source="fixture",
    ) for index in range(61))


def test_every_history_price_comparison_uses_raw_coordinate_and_preserves_quote_and_flow():
    bars = _bars()
    context = BuildHistoryContext(bars)
    original = (bars, context)
    raw_bars, raw_context = RebaseHistoryPrices(bars, context, 2)
    quote = replace(BuildMarketQuote(), source_time=AFTERNOON, received_time=AFTERNOON, price=21, previous_close=20,
                    open_price=20.5, high=21.5, low=20, volume=1_000_000)
    options = {"intraday_minutes": {quote.code: BuildTailMinuteBars()}}
    actual = _builder().build(
        (quote,), {quote.code: bars[-20:]}, AFTERNOON, history_summaries={quote.code: context},
        history_price_bases={quote.code: BuildHistoryPriceBasis(20, 10)}, **options,
    )[0]
    expected = _builder().build(
        (quote,), {quote.code: raw_bars[-20:]}, AFTERNOON, history_summaries={quote.code: raw_context},
        history_price_bases={quote.code: BuildHistoryPriceBasis(20, 20)}, **options,
    )[0]
    assert actual == expected and actual.quote is quote
    assert actual.model_history_quality is None
    assert actual.optional_value("qfq_return_1d") == pytest.approx(0.05)
    assert actual.optional_value("return_3d") == pytest.approx(5)
    assert actual.optional_value("ma20") == 20
    assert actual.optional_value("prior_high_20d") == pytest.approx(20.4)
    assert actual.optional_value("qfq_average_amount_20d") == 100_000_000
    assert raw_bars[-1].volume == bars[-1].volume and raw_bars[-1].amount == bars[-1].amount
    assert original == (bars, context) and bars[-1].close == 10
    assert actual.quote.source_time == AFTERNOON and actual.quote.data_version == quote.data_version


@pytest.mark.parametrize("previous", (5, 0, -1, float("nan"), float("inf"), None))
def test_changed_or_invalid_previous_close_never_guesses_an_adjustment_factor(previous):
    quote = replace(BuildMarketQuote(), price=5, previous_close=previous, pct_change=0)
    feature = _builder().build(
        (quote,), {quote.code: _bars()}, AFTERNOON,
        history_price_bases={quote.code: BuildHistoryPriceBasis(10, 10)},
    )[0]
    assert feature.quote is quote and feature.quote.price == 5 and feature.quote.pct_change == 0
    assert feature.model_history_quality.failure == "history_price_basis_unavailable"
    assert feature.optional_value("qfq_return_1d") is None
    assert feature.optional_value("return_3d") is None and feature.optional_value("ma20") is None
    assert feature.missing_reasons["history_price_basis"] == "history_price_basis_unavailable"


def test_missing_pair_or_conflicting_history_never_defaults_to_unit_scale():
    quote = replace(BuildMarketQuote(), previous_close=10)
    for bases in ({}, {quote.code: BuildHistoryPriceBasis(10, 9)}):
        feature = _builder().build((quote,), {quote.code: _bars()}, AFTERNOON, history_price_bases=bases)[0]
        assert feature.model_history_quality.failure == "history_price_basis_unavailable"
        assert feature.optional_value("qfq_return_1d") is None


def test_corrected_anchor_bar_precedes_the_published_summary():
    bars = _bars()
    context = BuildHistoryContext(bars)
    quote = replace(BuildMarketQuote(), previous_close=20)
    basis = {quote.code: BuildHistoryPriceBasis(20, 10)}
    corrected = replace(bars[-1], close=9.5)
    builder = _builder()

    def build(raw):
        return builder.build((quote,), {quote.code: raw}, AFTERNOON, history_summaries={quote.code: context},
                             history_price_bases=basis)[0]

    assert build((*bars, corrected)).missing_reasons["history_price_basis"] == "history_price_basis_unavailable"
    assert build((*bars, corrected, bars[-1])) == build(bars)
    assert build(bars[:-1]) == build(bars)


def test_same_trade_dates_keep_each_stocks_own_close():
    first = replace(BuildMarketQuote("600001"), previous_close=10)
    second = replace(BuildMarketQuote("600002"), previous_close=20)
    bars = _bars()
    histories = {first.code: bars, second.code: (*bars[:-1], replace(bars[-1], close=20))}
    bases = {first.code: BuildHistoryPriceBasis(10, 10), second.code: BuildHistoryPriceBasis(20, 20)}
    snapshots = _builder().build((first, second), histories, AFTERNOON, history_price_bases=bases)
    assert [feature.optional_value("qfq_return_1d") for feature in snapshots] == pytest.approx([0.2, -0.4])


def test_invalid_older_bar_is_rejected_even_when_latest_bar_matches():
    bars = _bars()
    quote = BuildMarketQuote()
    invalid = replace(bars[0], trade_date="bad-date")
    with pytest.raises(ValueError, match="bad-date"):
        _builder().build(
            (quote,), {quote.code: (invalid, *bars[1:])}, AFTERNOON,
            history_price_bases={quote.code: BuildHistoryPriceBasis(10, 10)},
        )


def test_summary_date_is_checked_only_when_it_supplies_a_closing_price():
    quote = BuildMarketQuote()
    context = replace(BuildHistoryContext(_bars()), latest_trade_date="bad-date")
    builder = _builder()
    with pytest.raises(ValueError, match="bad-date"):
        builder.build((quote,), {}, AFTERNOON, history_summaries={quote.code: context})
    no_close = replace(context, return_anchors=())
    feature, = builder.build((quote,), {}, AFTERNOON, history_summaries={quote.code: no_close})
    assert feature.missing_reasons["history_price_basis"] == "history_price_basis_unavailable"


def test_incomplete_same_day_summary_keeps_rebased_bars_for_previous_session_metrics():
    bars = _bars()
    today = replace(bars[-1], trade_date=AFTERNOON.date().isoformat(), close=50)
    history = (*bars, today)
    context = replace(BuildHistoryContext(history), previous_profile=None)
    scaled_bars, scaled_context = RebaseHistoryPrices(history, context, 2.0)
    quote = replace(BuildMarketQuote(), previous_close=20)

    def build(raw, summary, qfq_close):
        return _builder().build((quote,), {quote.code: raw}, AFTERNOON, history_summaries={quote.code: summary},
                                history_price_bases={quote.code: BuildHistoryPriceBasis(20, qfq_close)})[0]

    actual = build(history, context, 10)
    assert actual == build(scaled_bars, scaled_context, 20)
    assert actual.optional_value("ma20") == 20


def test_same_day_anchor_requires_a_real_close_quote_and_preview_keeps_its_market_day():
    previous, day = date(2026, 7, 15), date(2026, 7, 16)
    basis = HistoryPriceBasis(day, previous, (
        HistoryPriceAnchor(previous, 100, 50), HistoryPriceAnchor(day, 50, 50),
    ), "paired-snapshot")
    quote = replace(BuildMarketQuote(), price=50, previous_close=50, source_time=AFTERNOON)
    closes = {previous: 50, day: 50}
    assert ResolveHistoryPriceScale(quote, basis, observed_at=AFTERNOON.replace(hour=17), historical_closes=closes) is None
    closing = replace(quote, source_time=AFTERNOON.replace(hour=15, minute=0))
    assert ResolveHistoryPriceScale(closing, basis, observed_at=AFTERNOON.replace(hour=17), historical_closes=closes) == 1
    assert ResolveHistoryPriceScale(replace(closing, price=49), basis, observed_at=AFTERNOON.replace(hour=17), historical_closes=closes) is None
    weekend = AFTERNOON.replace(day=18)
    preview = PreviewContext("fixture-preview", day, weekend)
    assert ResolveHistoryPriceScale(closing, basis, observed_at=weekend, historical_closes=closes, preview_context=preview) == 1
    assert ResolveHistoryPriceScale(quote, basis, observed_at=weekend, historical_closes=closes, preview_context=preview) is None
    assert ResolveHistoryPriceScale(replace(closing, is_suspended=True), basis, observed_at=weekend, historical_closes=closes, preview_context=preview) is None


def test_estimated_or_unpaired_completed_session_cannot_supply_the_price_anchor():
    source = HistoryInput(61, 0, ("600001",))
    dates = source.current.calendar_dates[-3:]
    window = source.window("600001", dates)
    missing = PublishedHistoryCell("600001", dates[-1], "unknown_missing", None, None)
    aligned = BuildAlignedHistoryBars(PublishedHistoryWindow("600001", (*window.cells[:-1], missing)), dates)
    assert aligned.bars[-1].trade_date == dates[-1].isoformat()
    assert dates[-1] in aligned.estimated_dates
    assert all(anchor.trade_date != dates[-1] for anchor in aligned.price_anchors)
    basis = HistoryPriceBasis(
        NOW.date(), dates[-1], tuple(a for a in aligned.price_anchors if a.trade_date == dates[-1]),
        "paired-snapshot",
    )
    quote = replace(BuildMarketQuote(), source_time=NOW, previous_close=window.cells[-2].unadjusted.close_price)
    assert ResolveHistoryPriceScale(quote, basis, observed_at=NOW, historical_closes={d: 10 for d in dates}) is None


@pytest.mark.parametrize("suspended", (True, False))
def test_reconstructed_price_keeps_the_history_bar_but_cannot_anchor_a_live_quote(suspended: bool) -> None:
    source = HistoryInput(61, 0, ("600001",))
    days = source.current.calendar_dates[-2:]
    window = source.window("600001", days)
    first, last = window.cells
    assert last.unadjusted is not None and last.qfq is not None
    raw, qfq = last.unadjusted, last.qfq
    if suspended:
        raw = replace(raw, trading_status="suspended", volume=0, amount=0)
        qfq = replace(qfq, trading_status="suspended", volume=0, amount=0)
        last = replace(last, status="supplier_marked_suspended", unadjusted=raw, qfq=qfq)
    observed = BuildAlignedHistoryBars(replace(window, cells=(first, last)), days)
    rebuilt = replace(last, qfq=replace(qfq, reconstructed_from=days[-1]))
    aligned = BuildAlignedHistoryBars(replace(window, cells=(first, rebuilt)), days)
    assert aligned.bars == (*observed.bars[:-1], replace(observed.bars[-1], qfq_reconstructed=True))
    assert [anchor.trade_date for anchor in observed.price_anchors] == list(days)
    assert [anchor.trade_date for anchor in aligned.price_anchors] == [days[0]]
    quote = replace(BuildMarketQuote(), source_time=NOW, previous_close=raw.close_price)
    closes = {day: bar.close for day, bar in zip(days, aligned.bars)}
    for history, expected in ((observed, 1.0), (aligned, None)):
        anchors = tuple(anchor for anchor in history.price_anchors if anchor.trade_date == days[-1])
        basis = HistoryPriceBasis(NOW.date(), days[-1], anchors, "paired-snapshot")
        assert ResolveHistoryPriceScale(quote, basis, observed_at=NOW, historical_closes=closes) == expected


class _HalfQfqHistory(HistoryInput):
    @staticmethod
    def window(code, dates):
        original = HistoryInput.window(code, dates)
        return replace(original, cells=tuple(replace(cell, qfq=replace(
            cell.qfq, open_price=cell.qfq.open_price / 2, close_price=cell.qfq.close_price / 2,
            high_price=cell.qfq.high_price / 2, low_price=cell.qfq.low_price / 2,
        )) for cell in original.cells))


@pytest.mark.parametrize("sessions,rank,sequence", ((251, True, False), (61, False, True)))
def test_real_preload_and_quote_cache_keep_completed_v1_v5_inputs_but_preserve_price_failure(sessions, rank, sequence):
    source = _HalfQfqHistory(252, 0, ("600001",))
    history = BuildHistoryProjectionCache(source, sessions, rank=rank, sequence=sequence)
    history.initialize(cancelled=lambda: False)
    entry = history.entries()["600001"]
    completed = history.completed_model_inputs(("600001",), NOW)[0]
    assert completed.quality.failure is None
    basis = history.price_bases(("600001",), NOW)["600001"]
    anchor = next(a for a in basis.anchors if a.trade_date == basis.previous_trade_date)
    assert anchor.raw_close / anchor.qfq_close == 2
    quote = replace(BuildMarketQuote(), source_time=NOW, received_time=NOW, previous_close=anchor.raw_close, price=anchor.raw_close * 1.01)
    gateway, references = Mock(spec=MarketDataGateway), Mock(spec=PublishedReferences)
    references.model_industries.return_value = {}
    cache = QuoteCache(QuoteCacheDependencies(gateway, _builder(), history, references),
                       market_ttl_seconds=1, candidate_capacity=10, monotonic=lambda: 0)
    def build(value):
        return cache.build_market_features((value,), {"600001": entry.bars}, NOW, action_restrictions={})[0]
    good = build(quote)
    bad = build(replace(quote, previous_close=anchor.raw_close / 2))
    recovered = build(quote)
    assert good.model_history_quality.failure is None
    assert bad.model_history_quality.failure == "history_price_basis_unavailable"
    assert recovered == good
    assert good.quote.price == bad.quote.price == quote.price
    assert bad.model_sequence is completed.sequence and recovered.model_sequence is completed.sequence
    for name, value in completed.learned_rank_values:
        assert bad.values[name] == recovered.values[name] == value
    assert history.entries()["600001"] is entry
    assert history.completed_model_inputs(("600001",), NOW)[0] == completed


def test_equal_price_with_changed_previous_close_cannot_reuse_cached_factors():
    policy = LoadRuntimeSettings("config/runtime.json").market_data.cache_policy
    cache = BoundedLruCache(policy, wall_clock=lambda: AFTERNOON)
    try:
        builder = _builder(cache)
        quote = replace(BuildMarketQuote(), price=10.1, previous_close=10)
        bases = {quote.code: BuildHistoryPriceBasis(10, 10)}
        def build(previous):
            return builder.build((replace(quote, previous_close=previous),), {quote.code: _bars()}, AFTERNOON,
                                 history_price_bases=bases)[0]
        first, changed, restored = build(10), build(5), build(10)
        assert first.optional_value("qfq_return_1d") == pytest.approx(0.01)
        assert changed.optional_value("qfq_return_1d") is None
        assert changed.model_history_quality.failure == "history_price_basis_unavailable"
        assert restored == first
    finally:
        cache.stop()


@pytest.fixture
def v3_builder():
    settings = LoadStrategySettings("config/strategy.json", scoring_profile="v3")
    cache = BoundedLruCache(LoadRuntimeSettings("config/runtime.json").market_data.cache_policy, wall_clock=lambda: AFTERNOON)
    try:
        yield FeatureBuilder.from_settings(settings, (20, 40, 60), cache)
    finally:
        cache.stop()


def test_v3_intraday_uses_verified_qfq_and_preserves_own_signals_when_sharing_raw_factors(v3_builder):
    bars = list(_bars())
    bars[-5] = replace(bars[-5], close=9)
    quote = replace(
        BuildMarketQuote(), source_time=AFTERNOON, received_time=AFTERNOON,
        price=21, previous_close=20, open_price=20.5, high=21.5, low=20, volume=2_000_000,
    )
    shared = RoundFactors()
    options = {
        "history_price_bases": {quote.code: BuildHistoryPriceBasis(20, 10)},
        "history_summaries": {quote.code: BuildHistoryContext(tuple(bars))},
        "round_factors": shared,
    }
    histories = {quote.code: tuple(bars[-20:])}
    other, = _builder().build((quote,), histories, AFTERNOON, **options)
    feature, = v3_builder.build((quote,), histories, AFTERNOON, **options)
    assert set(feature.values) - set(other.values) == set(V3_SIGNAL_KEYS)
    assert feature.missing_fields == other.missing_fields
    assert feature.values["return_5d"] == other.values["return_5d"] == pytest.approx(100 * (10.5 / 9 - 1))
    row = V3_TOMORROW_PLAN.build_features(feature)
    assert row is not None and len(row) == 10
    assert row[6:] == pytest.approx((0.05, 10.5 / 9 - 1, 2.0, pstdev([0.0] * 17 + [-0.1, 1 / 9, 0.05])))
    missing = V3_TOMORROW_PLAN.build_features(other)
    assert missing is not None and missing[:6] == row[:6] and all(math.isnan(x) for x in missing[6:])
    short, = v3_builder.build(
        (quote,),
        {quote.code: tuple(bars[-4:])},
        AFTERNOON,
        history_price_bases=options["history_price_bases"],
        intraday_minutes={quote.code: BuildTailMinuteBars()},
    )
    assert set(V3_SIGNAL_KEYS).isdisjoint(short.missing_fields)
    partial = V3_TOMORROW_PLAN.build_features(short)
    assert partial is not None and partial[:7] == row[:7] and all(math.isnan(x) for x in partial[7:])


@pytest.mark.parametrize("preview", (False, True))
def test_v3_ex_rights_close_uses_twenty_prior_sessions_even_with_signal_bar_already_published(preview, v3_builder):
    bars = list(_bars())
    bars[-20] = replace(bars[-20], close=8)
    day = AFTERNOON.date()
    closing = AFTERNOON.replace(hour=15, minute=0)
    observed = closing + timedelta(days=2) if preview else closing
    context = PreviewContext("v3-preview", day, observed) if preview else None
    quote = replace(
        BuildMarketQuote(), source_time=closing, received_time=closing, price=10.5,
        previous_close=10, open_price=10, high=10.6, low=9.9, volume=2_000_000,
    )
    basis = HistoryPriceBasis(day, day - timedelta(days=1), (
        HistoryPriceAnchor(day - timedelta(days=1), 20, 10), HistoryPriceAnchor(day, 10.5, 10.5),
    ), "v3-fixture")
    bars.append(replace(bars[-1], trade_date=day.isoformat(), close=10.5, volume=50_000_000))

    def build(value):
        return v3_builder.build(
            (value,),
            {quote.code: tuple(bars[-20:])},
            observed,
            history_price_bases={quote.code: basis},
            history_summaries={quote.code: BuildHistoryContext(tuple(bars))},
            preview_context=context,
        )[0]

    assert V3_TOMORROW_PLAN.build_features(build(replace(quote, source_time=AFTERNOON))) is None
    row = V3_TOMORROW_PLAN.build_features(build(quote))
    assert row is not None
    assert row[6:] == pytest.approx((0.05, 0.05, 2.0, pstdev([0.25, 0.05] + [0.0] * 18)))
    bars[-21] = replace(bars[-21], session_kind=HistorySessionKind.ESTIMATED)
    gap = V3_TOMORROW_PLAN.build_features(build(quote))
    assert gap is not None and gap[:9] == row[:9] and math.isnan(gap[9])


@pytest.mark.parametrize("kind", (HistorySessionKind.SUSPENDED, HistorySessionKind.ESTIMATED, HistorySessionKind.TRADING))
def test_v3_freeze_replay_preserves_observation_gaps_and_independent_raw_volume(kind, v3_builder):
    bars = list(_bars()[-20:])
    rebuilt = kind is HistorySessionKind.TRADING
    bars[-5] = replace(bars[-5], session_kind=kind, qfq_reconstructed=rebuilt)
    quote = replace(
        BuildMarketQuote(), source_time=AFTERNOON, received_time=AFTERNOON, price=10, previous_close=10,
        open_price=10, high=10.1, low=9.9, volume=2_000_000,
    )
    feature, = v3_builder.build(
        (quote,), {quote.code: tuple(bars)}, AFTERNOON, history_price_bases={quote.code: BuildHistoryPriceBasis(10, 10)}
    )
    native = TomorrowNativeInput(
        trade_date=AFTERNOON.date(),
        phase="final_review",
        data_version="fixture",
        config_version="fixture",
        evaluated_at=AFTERNOON,
        market_features=(feature,),
        requested_codes=(quote.code,),
        candidate_features=(feature,),
        preselect_max_age_seconds=30,
        score_max_age_seconds=30,
    )
    replay = DecodeReplayNative(EncodeReplayNative(native))
    for saved in (*replay.market_features, *replay.candidate_features):
        assert tuple(saved.values[key] for key in V3_SIGNAL_KEYS) == (0.0, None, 2.0 if rebuilt else None, None)
        row = V3_TOMORROW_PLAN.build_features(saved)
        assert row is not None and row[6] == 0.0 and math.isnan(row[7]) and math.isnan(row[9])
        assert (row[8] == 2.0) if rebuilt else math.isnan(row[8])
