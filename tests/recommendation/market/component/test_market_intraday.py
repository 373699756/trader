from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from datetime import date, timezone

from tests.helpers.recommendation.market_data import (
    AFTERNOON,
    FEATURE_WEIGHT_POLICY,
    LONG_POLICY,
    MARKET_REGIME_POLICY,
    NEWS_POLICY,
    NOW,
    TAIL_POLICY,
    BlockingIntradayClient,
    Board,
    BoundedExecutor,
    BoundedLruCache,
    DailyBar,
    EastmoneyClient,
    FailingIntradayClient,
    FakeSession,
    FeatureBuilder,
    LoadRuntimeSettings,
    MutableMonotonic,
    Path,
    PriceAdjustment,
    SequenceIntradayClient,
    SourceLaneScheduler,
    StaticGateway,
    StaticHistoryClient,
    StaticIntradayClient,
    BuildHistoryPriceBasis,
    BuildMarketQuote,
    BuildMarketService,
    BuildTailMinuteBars,
    pytest,
    replace,
    threading,
    time,
    timedelta,
)
from trader.recommendation.application.runtime.round_inputs import ProfileRoundInputs, RoundInputs
from trader.recommendation.domain.market.refresh import IntradayRefreshResult
from trader.recommendation.infra.market_data.market_cache_identity import MinuteContentVersion


def test_expired_outer_deadline_does_not_start_intraday_supplier_requests() -> None:
    intraday = StaticIntradayClient(BuildTailMinuteBars())
    service = BuildMarketService(
        StaticGateway((BuildMarketQuote(),)), StaticHistoryClient(),
        FeatureBuilder(NEWS_POLICY, TAIL_POLICY, MARKET_REGIME_POLICY, LONG_POLICY, FEATURE_WEIGHT_POLICY),
        intraday_client=intraday, wall_clock=lambda: AFTERNOON,
    )
    result = service.refresh_intraday_tail(("600001",), AFTERNOON, deadline=AFTERNOON - timedelta(seconds=1))
    assert intraday.calls == []
    assert result.inputs[0].restrictions == ("intraday_no_data",)
    batch = service.health()["intraday_tail_round"]
    assert batch["last_error_code"] == "intraday_batch_deadline"
    assert batch["boards"]["all"]["undispatched"] == 1
    assert batch["boards"]["all"]["sent"] == 0
    assert batch["boards"]["all"]["failed"] == 0


def test_intraday_round_keeps_dispatch_and_signal_coverage_by_board_until_recovery() -> None:
    clock = MutableMonotonic()
    bars = BuildTailMinuteBars()
    codes = ("300001", "600001", "688001")
    client = SequenceIntradayClient((bars[-10:], (), bars, bars, bars, bars))
    service = BuildMarketService(
        StaticGateway(tuple(BuildMarketQuote(code) for code in codes)), StaticHistoryClient(),
        FeatureBuilder(NEWS_POLICY, TAIL_POLICY, MARKET_REGIME_POLICY, LONG_POLICY, FEATURE_WEIGHT_POLICY),
        intraday_client=client, intraday_workers=1, monotonic=clock, wall_clock=lambda: AFTERNOON,
    )
    assert service.health()["intraday_tail_round"] is None
    result = service.refresh_intraday_tail(codes, AFTERNOON)
    batch = service.health()["intraday_tail_round"]
    assert batch["checked_at"] == batch["completed_at"] == batch["latest_source_time"] == AFTERNOON.isoformat()
    assert batch["last_error_code"] == "intraday_empty"
    assert batch["boards"]["all"] == {
        "planned": 3, "sent": 3, "reused": 0, "undispatched": 0, "no_data": 1,
        "incomplete": 1, "covered": 1, "stale": 0, "failed": 1,
    }
    assert batch["boards"]["main"]["no_data"] == batch["boards"]["main"]["failed"] == 1
    assert batch["boards"]["chinext"]["incomplete"] == batch["boards"]["star"]["covered"] == 1
    assert batch["boards"]["unknown"]["planned"] == 0
    assert result.inputs[0].restrictions == ()
    assert result.inputs[1].restrictions == ("intraday_no_data",)
    service.intraday.record_feature_coverage(("300001",), ())
    assert service.health()["intraday_tail_round"] == batch

    clock.value = 46
    service.refresh_intraday_tail(codes, AFTERNOON + timedelta(seconds=46))
    recovered = service.health()["intraday_tail_round"]
    assert recovered["last_error_code"] is None
    assert recovered["boards"]["all"]["covered"] == 3
    assert recovered["boards"]["all"]["failed"] == 0
    assert batch["boards"]["all"]["failed"] == 1


def test_intraday_round_separates_staleness_from_sequence_and_cache_hits() -> None:
    runtime = LoadRuntimeSettings(Path(__file__).parents[4] / "config" / "runtime.json")
    clock = MutableMonotonic()

    def wall_clock():
        return AFTERNOON + timedelta(seconds=clock.value)

    cache = BoundedLruCache(
        runtime.market_data.cache_policy, cadence_seconds=runtime.pipeline.cadence_seconds,
        monotonic=clock, wall_clock=wall_clock,
    )
    service = BuildMarketService(
        StaticGateway((BuildMarketQuote(),)), StaticHistoryClient(),
        FeatureBuilder(NEWS_POLICY, TAIL_POLICY, MARKET_REGIME_POLICY, LONG_POLICY, FEATURE_WEIGHT_POLICY),
        intraday_client=StaticIntradayClient(BuildTailMinuteBars()), cache=cache,
        source_contracts=runtime.market_data.source_contracts, config_version=runtime.config_version,
        monotonic=clock, wall_clock=wall_clock,
    )
    clock.value = 90
    service.refresh_intraday_tail(("600001",), wall_clock())
    fresh = service.health()["intraday_tail_round"]
    assert fresh["last_error_code"] is None
    assert fresh["boards"]["all"]["sent"] == fresh["boards"]["main"]["covered"] == 1
    assert fresh["boards"]["main"]["stale"] == 0
    clock.value = 91
    service.refresh_intraday_tail(("600001",), wall_clock())
    aged = service.health()["intraday_tail_round"]
    assert aged["last_error_code"] == "intraday_stale"
    assert aged["boards"]["all"]["covered"] == aged["boards"]["main"]["stale"] == 1
    assert aged["boards"]["all"]["reused"] == 1
    assert aged["boards"]["all"]["sent"] == aged["boards"]["all"]["undispatched"] == 0
    assert aged["latest_source_time"] == AFTERNOON.isoformat()


def test_intraday_round_reports_provider_failure_without_raw_error_text() -> None:
    service = BuildMarketService(
        StaticGateway((BuildMarketQuote(),)), StaticHistoryClient(),
        FeatureBuilder(NEWS_POLICY, TAIL_POLICY, MARKET_REGIME_POLICY, LONG_POLICY, FEATURE_WEIGHT_POLICY),
        intraday_client=FailingIntradayClient(), wall_clock=lambda: AFTERNOON,
    )
    service.refresh_intraday_tail(("600001",), AFTERNOON)
    batch = service.health()["intraday_tail_round"]
    assert batch["last_error_code"] == "intraday_source_failed"
    assert batch["latest_source_time"] is None
    assert batch["boards"]["main"]["failed"] == batch["boards"]["main"]["no_data"] == 1
    assert "offline" not in str(batch)


def test_intraday_round_counts_shared_union_once_and_rejects_older_diagnostics() -> None:
    client = StaticIntradayClient(BuildTailMinuteBars()[-10:])
    codes = ("300001", "600001", "688001")
    service = BuildMarketService(
        StaticGateway(tuple(BuildMarketQuote(code) for code in codes)), StaticHistoryClient(),
        FeatureBuilder(NEWS_POLICY, TAIL_POLICY, MARKET_REGIME_POLICY, LONG_POLICY, FEATURE_WEIGHT_POLICY),
        intraday_client=client, intraday_workers=1, wall_clock=lambda: AFTERNOON,
    )
    profiles = ("v1", "v2")
    deadline = time.monotonic() + 5.0
    inputs = RoundInputs(profiles, lambda: deadline - time.monotonic())

    def refresh(index: int) -> IntradayRefreshResult:
        return service.refresh_intraday_tail(
            codes[index:index + 2], AFTERNOON, round_inputs=ProfileRoundInputs(profiles[index], inputs),
        )

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = tuple(pool.map(refresh, (0, 1)))
    assert client.calls == list(codes)
    assert tuple(tuple(item.code for item in result.inputs) for result in results) == (codes[:2], codes[1:])
    batch = service.health()["intraday_tail_round"]
    assert batch["last_error_code"] == "intraday_series_incomplete"
    assert batch["boards"]["all"]["planned"] == batch["boards"]["all"]["sent"] == 3
    assert batch["boards"]["all"]["incomplete"] == 3
    service.refresh_intraday_tail(("600001",), AFTERNOON - timedelta(seconds=1))
    assert service.health()["intraday_tail_round"] == batch


def test_eastmoney_normalizes_unadjusted_intraday_minutes() -> None:
    payload = {
        "data": {
            "trends": [
                "2026-07-16 14:49,10.00,10.10,10.20,9.90,100,1010,10.05",
                "2026-07-16 14:50,10.10,10.20,10.30,10.00,150,1530,10.10",
                "invalid,row",
            ]
        }
    }
    session = FakeSession([payload, payload])
    received_at = AFTERNOON + timedelta(seconds=2)
    client = EastmoneyClient(
        worker_pool=None,
        timeout_seconds=2,
        session_factory=lambda: session,
        wall_clock=lambda: received_at,
        monotonic=lambda: 100.0,
    )

    bars = client.fetch_intraday_minutes("600001", now=AFTERNOON)

    assert [bar.close for bar in bars] == [10.1, 10.2]
    assert [bar.volume for bar in bars] == [100.0, 150.0]
    assert bars[-1].source_time.isoformat() == "2026-07-16T14:50:00+08:00"
    assert bars[-1].received_time == received_at
    assert {bar.data_version for bar in bars} == {MinuteContentVersion(bars)}
    assert bars[-1].source == "eastmoney_intraday"
    assert session.calls[0][0][0].endswith("/api/qt/stock/trends2/get")
    assert session.calls[0][1]["params"]["ndays"] == "1"
    assert "fqt" not in session.calls[0][1]["params"]
    assert session.calls[0][1]["timeout"] == 2
    assert session.calls[0][1]["cancel_requested"]() is False
    assert client.fetch_intraday_minutes("600001", now=AFTERNOON, deadline=100.5) == bars
    assert session.calls[1][1]["timeout"] == 0.5
    assert session.calls[1][1]["deadline"] == 100.5
    with pytest.raises(RuntimeError, match="eastmoney_request_cancelled_or_expired"):
        client.fetch_intraday_minutes("600001", now=AFTERNOON, deadline=100.0)
    with pytest.raises(RuntimeError, match="eastmoney_request_cancelled_or_expired"):
        client.fetch_intraday_minutes("600001", now=AFTERNOON, cancelled=lambda: True)
    assert len(session.calls) == 2


@pytest.mark.parametrize("changed_field", ("close", "volume", "source_time", "source"))
def test_minute_content_identity_tracks_older_bar_corrections_but_not_delivery(changed_field) -> None:
    bars = BuildTailMinuteBars()
    delivered_again = tuple(
        replace(bar, received_time=bar.received_time + timedelta(seconds=45), data_version="another-poll")
        for bar in reversed(bars)
    )
    assert MinuteContentVersion(delivered_again) == MinuteContentVersion(bars)
    corrected = replace(
        bars[0],
        **{
            changed_field: {
                "close": bars[0].close + 0.01,
                "volume": 123456.0,
                "source_time": bars[0].source_time - timedelta(minutes=1),
                "source": "another-source",
            }[changed_field]
        },
    )
    assert MinuteContentVersion((corrected, *bars[1:])) != MinuteContentVersion(bars)


@pytest.mark.parametrize("utc_clock", (False, True))
def test_minute_refresh_separates_content_receipt_and_expired_qualification(utc_clock) -> None:
    runtime = LoadRuntimeSettings(Path(__file__).parents[4] / "config" / "runtime.json")
    monotonic = MutableMonotonic()

    def wall_clock():
        now = AFTERNOON + timedelta(seconds=monotonic.value)
        return now.astimezone(timezone.utc) if utc_clock else now

    original = BuildTailMinuteBars()
    repeated = tuple(replace(bar, received_time=AFTERNOON + timedelta(seconds=46)) for bar in original)
    corrected = (replace(repeated[0], close=repeated[0].close + 0.01), *repeated[1:])
    intraday = SequenceIntradayClient((original, repeated, repeated, corrected, corrected))
    cache: BoundedLruCache[object] = BoundedLruCache(
        runtime.market_data.cache_policy,
        cadence_seconds=runtime.pipeline.cadence_seconds,
        monotonic=monotonic,
        wall_clock=wall_clock,
    )
    service = BuildMarketService(
        StaticGateway((BuildMarketQuote(),)),
        StaticHistoryClient(),
        FeatureBuilder(NEWS_POLICY, TAIL_POLICY, MARKET_REGIME_POLICY, LONG_POLICY, FEATURE_WEIGHT_POLICY),
        intraday_client=intraday,
        cache=cache,
        source_contracts=runtime.market_data.source_contracts,
        config_version=runtime.config_version,
        monotonic=monotonic,
        wall_clock=wall_clock,
    )

    first = service.refresh_intraday_tail(("600001",), wall_clock())
    assert first.checked_at.utcoffset() == first.completed_at.utcoffset() == timedelta(hours=8)
    monotonic.value = 5
    cached = service.refresh_intraday_tail(("600001",), wall_clock())
    assert cached.data_version == first.data_version
    assert cached.checked_at > first.checked_at
    assert cached.inputs[0].received_at == first.inputs[0].received_at
    assert service.intraday.status().success_count == 1

    monotonic.value = 46
    repeated_result = service.refresh_intraday_tail(("600001",), wall_clock())
    assert repeated_result.data_version == first.data_version
    assert repeated_result.inputs == first.inputs
    assert repeated_result.inputs[0].received_at > first.inputs[0].received_at
    assert repeated_result.inputs[0].source_time == first.inputs[0].source_time

    monotonic.value = 89
    # The existing cache entry is still fresh; no supplier request is required.
    unchanged = service.refresh_intraday_tail(("600001",), wall_clock())
    assert unchanged.data_version == first.data_version
    monotonic.value = 92
    aged = service.refresh_intraday_tail(("600001",), wall_clock())
    assert aged.inputs[0].content_version == first.inputs[0].content_version
    assert aged.data_version != first.data_version
    assert aged.inputs[0].restrictions == ("intraday_data_degraded",)
    monotonic.value = 138
    revised = service.refresh_intraday_tail(("600001",), wall_clock())
    assert revised.inputs[0].content_version != first.inputs[0].content_version
    assert revised.inputs[0].source_time == first.inputs[0].source_time
    assert revised.inputs[0].restrictions == ("intraday_data_degraded",)
    monotonic.value = 184
    expired = service.refresh_intraday_tail(("600001",), wall_clock())
    assert expired.data_version == revised.data_version
    assert expired.used_fallback
    assert service.intraday.status().success_count == 5


def test_intraday_tail_has_a_lane_independent_from_full_market_refresh() -> None:
    pool = BoundedExecutor(worker_count=2, queue_capacity=2, thread_name_prefix="test-source-tail")
    lanes = SourceLaneScheduler(pool)
    full_started = threading.Event()
    release_full = threading.Event()

    def blocked_full_market() -> str:
        full_started.set()
        assert release_full.wait(2.0)
        return "market"

    pool.start()
    try:
        full = lanes.submit("eastmoney", "market", NOW, blocked_full_market)
        assert full_started.wait(1.0)
        tail = lanes.submit("eastmoney_intraday", "tail", NOW, lambda: "tail")

        assert tail.result(timeout=0.5) == "tail"
        assert not full.done()
        release_full.set()
        assert full.result(timeout=1.0) == "market"
    finally:
        release_full.set()
        lanes.stop(wait=True, timeout_seconds=1.0)
        pool.stop(wait=True, cancel_futures=True)


def test_expired_unified_intraday_cache_triggers_a_new_physical_load() -> None:
    runtime = LoadRuntimeSettings(Path(__file__).parents[4] / "config" / "runtime.json")
    monotonic = MutableMonotonic()
    cache: BoundedLruCache[object] = BoundedLruCache(
        runtime.market_data.cache_policy,
        cadence_seconds=runtime.pipeline.cadence_seconds,
        monotonic=monotonic,
        wall_clock=lambda: NOW,
    )
    intraday = StaticIntradayClient(BuildTailMinuteBars())
    service = BuildMarketService(
        StaticGateway((BuildMarketQuote(),)),
        StaticHistoryClient(),
        FeatureBuilder(NEWS_POLICY, TAIL_POLICY, MARKET_REGIME_POLICY, LONG_POLICY, FEATURE_WEIGHT_POLICY),
        intraday_client=intraday,
        cache=cache,
        source_contracts=runtime.market_data.source_contracts,
        config_version=runtime.config_version,
        intraday_ttl_seconds=45,
        monotonic=monotonic,
        wall_clock=lambda: NOW,
    )

    service.intraday.load(("600001",), NOW)
    monotonic.value = 45.001
    service.intraday.load(("600001",), NOW)

    assert intraday.calls == ["600001", "600001"]


def test_out_of_order_intraday_refresh_keeps_last_valid_tail_input() -> None:
    monotonic = MutableMonotonic()
    current = BuildTailMinuteBars()
    older = tuple(
        replace(
            bar,
            source_time=bar.source_time - timedelta(days=1),
            received_time=bar.received_time - timedelta(days=1),
            data_version="intraday-old",
        )
        for bar in current
    )
    service = BuildMarketService(
        StaticGateway((BuildMarketQuote(),)),
        StaticHistoryClient(),
        FeatureBuilder(NEWS_POLICY, TAIL_POLICY, MARKET_REGIME_POLICY, LONG_POLICY, FEATURE_WEIGHT_POLICY),
        intraday_client=SequenceIntradayClient((current, older)),
        intraday_ttl_seconds=1,
        monotonic=monotonic,
    )

    first = service.fetch_candidate_features(("600001",), AFTERNOON, include_intraday_tail=True)
    monotonic.value = 2.0
    second = service.fetch_candidate_features(("600001",), AFTERNOON, include_intraday_tail=True)

    assert second[0].values["tail_return_30m"] == first[0].values["tail_return_30m"]
    assert second[0].values["tail_volume_ratio"] == first[0].values["tail_volume_ratio"]
    assert service.health()["intraday_out_of_order_count"] == 1


def test_feature_builder_derives_auditable_tail_inputs_without_fabricating_missing_values() -> None:
    builder = FeatureBuilder(NEWS_POLICY, TAIL_POLICY, MARKET_REGIME_POLICY, LONG_POLICY, FEATURE_WEIGHT_POLICY)
    available, missing = builder.build(
        (BuildMarketQuote(), BuildMarketQuote(code="600002")),
        {},
        AFTERNOON,
        intraday_minutes={"600001": BuildTailMinuteBars()},
    )

    assert available.values["tail_return_30m_pct"] == pytest.approx(2.0)
    assert available.values["tail_return_30m"] == pytest.approx(100.0)
    assert available.values["tail_volume_ratio_raw"] == pytest.approx(1.5)
    assert available.values["tail_volume_ratio"] == pytest.approx(75.0)
    tail_evidence = next(item for item in available.evidence if item.evidence_type == "intraday_tail")
    assert tail_evidence.source == "eastmoney_intraday"
    assert tail_evidence.published_at == AFTERNOON
    assert tail_evidence.received_at == AFTERNOON
    assert tail_evidence.data_version == "intraday"
    assert "30分钟收益=2.000000%" in tail_evidence.title
    assert "量比=1.500000" in tail_evidence.title
    assert missing.values["tail_return_30m_pct"] is None
    assert missing.values["tail_return_30m"] is None
    assert missing.values["tail_volume_ratio_raw"] is None
    assert missing.values["tail_volume_ratio"] is None
    assert "tail_return_30m" in missing.missing_fields


@pytest.mark.parametrize(
    ("price", "high", "low", "expected"),
    (
        (10.0, 12.0, 10.0, 0.0),
        (11.0, 12.0, 10.0, 50.0),
        (12.0, 12.0, 10.0, 100.0),
        (11.0, 10.0, 10.0, None),
        (float("nan"), 12.0, 10.0, None),
    ),
)
def test_close_location_has_exact_boundaries_and_preserves_missing(
    price: float,
    high: float,
    low: float,
    expected: float | None,
) -> None:
    quote = replace(BuildMarketQuote(), price=price, high=high, low=low)

    feature = FeatureBuilder(NEWS_POLICY, TAIL_POLICY, MARKET_REGIME_POLICY, LONG_POLICY, FEATURE_WEIGHT_POLICY).build(
        (quote,), {}, NOW
    )[0]

    if expected is None:
        assert feature.optional_value("close_location") is None
    else:
        assert feature.optional_value("close_location") == pytest.approx(expected)


def test_zero_historical_return_has_neutral_price_volume_confirmation() -> None:
    bars = tuple(
        DailyBar(
            trade_date=(date(2026, 7, 15) - timedelta(days=20 - index)).isoformat(),
            open_price=10.0,
            close=10.0,
            high=10.1,
            low=9.9,
            volume=1_000_000.0,
            amount=100_000_000.0,
            pct_change=0.0,
            adjustment=PriceAdjustment.QFQ,
            source="fixture",
        )
        for index in range(21)
    )
    quote = replace(BuildMarketQuote(), price=10.0, previous_close=10.0, amount=100_000_000.0)

    feature = FeatureBuilder(NEWS_POLICY, TAIL_POLICY, MARKET_REGIME_POLICY, LONG_POLICY, FEATURE_WEIGHT_POLICY).build(
        (quote,), {quote.code: bars}, NOW,
        history_price_bases={quote.code: BuildHistoryPriceBasis(10.0, 10.0)},
    )[0]

    assert feature.values["return_5d"] == pytest.approx(0.0)
    assert feature.values["price_volume_confirmation"] == pytest.approx(50.0)


def test_market_service_fetches_intraday_minutes_only_for_requested_candidate_mode() -> None:
    intraday = StaticIntradayClient(BuildTailMinuteBars())
    service = BuildMarketService(
        StaticGateway((BuildMarketQuote(),)),
        StaticHistoryClient(),
        FeatureBuilder(NEWS_POLICY, TAIL_POLICY, MARKET_REGIME_POLICY, LONG_POLICY, FEATURE_WEIGHT_POLICY),
        intraday_client=intraday,
        intraday_workers=1,
    )

    service.fetch_market_features(AFTERNOON)
    without_tail = service.fetch_candidate_features(("600001",), AFTERNOON)
    with_tail = service.fetch_candidate_features(
        ("600001",),
        AFTERNOON,
        include_intraday_tail=True,
    )

    assert intraday.calls == ["600001"]
    assert "tail_return_30m" not in without_tail[0].values
    assert "tail_return_30m" not in without_tail[0].missing_fields
    assert with_tail[0].values["tail_return_30m"] == pytest.approx(100.0)
    assert service.health()["intraday_tail_success_count"] == 1
    assert service.health()["intraday_tail_covered_rows"] == 1
    assert service.health()["intraday_tail_latest_source_time"] == AFTERNOON.isoformat()
    assert service.health()["intraday_tail_sources"] == ("eastmoney_intraday",)
    assert service.health()["intraday_tail_data_versions"] == ("intraday",)


def test_market_service_schedules_intraday_io_round_robin_across_boards() -> None:
    intraday = StaticIntradayClient(BuildTailMinuteBars())
    quotes = (
        replace(BuildMarketQuote(code="600001"), board=Board.MAIN),
        replace(BuildMarketQuote(code="600002"), board=Board.MAIN),
        replace(BuildMarketQuote(code="300001"), board=Board.CHINEXT),
        replace(BuildMarketQuote(code="688001"), board=Board.STAR),
    )
    service = BuildMarketService(
        StaticGateway(quotes),
        StaticHistoryClient(),
        FeatureBuilder(NEWS_POLICY, TAIL_POLICY, MARKET_REGIME_POLICY, LONG_POLICY, FEATURE_WEIGHT_POLICY),
        intraday_client=intraday,
        intraday_workers=1,
    )

    service.fetch_candidate_features(
        ("600001", "600002", "300001", "688001"),
        AFTERNOON,
        include_intraday_tail=True,
    )

    assert intraday.calls == ["600001", "300001", "688001", "600002"]


def test_intraday_cache_has_a_hard_entry_limit() -> None:
    intraday = StaticIntradayClient(BuildTailMinuteBars())
    service = BuildMarketService(
        StaticGateway((BuildMarketQuote(), BuildMarketQuote(code="600002"))),
        StaticHistoryClient(),
        FeatureBuilder(NEWS_POLICY, TAIL_POLICY, MARKET_REGIME_POLICY, LONG_POLICY, FEATURE_WEIGHT_POLICY),
        intraday_client=intraday,
        intraday_workers=1,
        intraday_cache_limit=1,
    )

    service.fetch_candidate_features(("600001",), AFTERNOON, include_intraday_tail=True)
    service.fetch_candidate_features(("600002",), AFTERNOON, include_intraday_tail=True)

    assert intraday.calls == ["600001", "600002"]
    assert service.health()["intraday_tail_cache_entries"] == 1


def test_intraday_failure_keeps_tomorrow_features_available_and_marks_missing() -> None:
    service = BuildMarketService(
        StaticGateway((BuildMarketQuote(),)),
        StaticHistoryClient(),
        FeatureBuilder(NEWS_POLICY, TAIL_POLICY, MARKET_REGIME_POLICY, LONG_POLICY, FEATURE_WEIGHT_POLICY),
        intraday_client=FailingIntradayClient(),
        intraday_workers=1,
    )

    result = service.fetch_candidate_features(
        ("600001",),
        AFTERNOON,
        include_intraday_tail=True,
    )

    assert len(result) == 1
    assert result[0].values["tail_return_30m"] is None
    assert result[0].values["tail_volume_ratio"] is None
    assert "tail_return_30m" in result[0].missing_fields
    assert service.health()["intraday_tail_error_count"] == 1
    assert service.health()["intraday_tail_last_error"] == "offline"


def test_intraday_health_requires_complete_tail_signals_for_coverage() -> None:
    intraday = StaticIntradayClient(BuildTailMinuteBars()[-10:])
    service = BuildMarketService(
        StaticGateway((BuildMarketQuote(),)),
        StaticHistoryClient(),
        FeatureBuilder(NEWS_POLICY, TAIL_POLICY, MARKET_REGIME_POLICY, LONG_POLICY, FEATURE_WEIGHT_POLICY),
        intraday_client=intraday,
        intraday_workers=1,
    )

    result = service.fetch_candidate_features(
        ("600001",),
        AFTERNOON,
        include_intraday_tail=True,
    )

    assert result[0].values["tail_return_30m"] is None
    assert result[0].values["tail_volume_ratio"] is None
    assert service.health()["intraday_tail_covered_rows"] == 0
    assert service.health()["intraday_tail_coverage_ratio"] == 0.0
    assert service.health()["intraday_tail_last_error"] == "intraday_series_incomplete"


def test_intraday_batch_deadline_cancels_and_drains_inflight_requests(market_worker_pool) -> None:
    intraday = BlockingIntradayClient()
    service = BuildMarketService(
        StaticGateway((BuildMarketQuote(),)),
        StaticHistoryClient(),
        FeatureBuilder(NEWS_POLICY, TAIL_POLICY, MARKET_REGIME_POLICY, LONG_POLICY, FEATURE_WEIGHT_POLICY),
        worker_pool=market_worker_pool,
        intraday_client=intraday,
        intraday_workers=1,
        intraday_batch_timeout_seconds=0.1,
    )

    started = time.monotonic()
    try:
        result = service.fetch_candidate_features(
            ("600001",),
            AFTERNOON,
            include_intraday_tail=True,
        )
    finally:
        intraday.release.set()

    assert time.monotonic() - started < 0.5
    assert intraday.finished.is_set()
    assert result[0].values["tail_return_30m"] is None
    assert service.health()["intraday_tail_last_error"] == "intraday_batch_deadline"


def test_cancelled_before_start_intraday_request_is_retried_on_next_refresh() -> None:
    # The injected executor owns concurrency; ensure the second request really stays queued.
    pool = BoundedExecutor(worker_count=1, queue_capacity=2, thread_name_prefix="test-intraday-cancel")
    intraday = BlockingIntradayClient()
    service = BuildMarketService(
        StaticGateway((BuildMarketQuote(), BuildMarketQuote(code="600002"))),
        StaticHistoryClient(),
        FeatureBuilder(NEWS_POLICY, TAIL_POLICY, MARKET_REGIME_POLICY, LONG_POLICY, FEATURE_WEIGHT_POLICY),
        worker_pool=pool,
        intraday_client=intraday,
        intraday_workers=1,
        intraday_batch_timeout_seconds=0.1,
    )

    first_refresh = threading.Thread(
        target=service.refresh_intraday_tail,
        args=(("600001", "600002"), AFTERNOON),
    )
    pool.start()
    try:
        first_refresh.start()
        assert intraday.started.wait(1.0)
        first_refresh.join(1.0)
        assert not first_refresh.is_alive()
        assert intraday.calls == ["600001"]
        batch = service.health()["intraday_tail_round"]
        assert batch["boards"]["all"]["planned"] == batch["boards"]["all"]["no_data"] == 2
        assert batch["boards"]["all"]["sent"] == batch["boards"]["all"]["failed"] == 1
        assert batch["boards"]["all"]["undispatched"] == 1
        intraday.release.set()
        assert intraday.finished.wait(1.0)
        service.refresh_intraday_tail(("600001", "600002"), AFTERNOON)
    finally:
        intraday.release.set()
        first_refresh.join(2.0)
        pool.stop(cancel_futures=True)

    assert intraday.calls == ["600001", "600002"]


def test_source_lane_intraday_batch_timeout_returns_without_waiting_for_blocked_io() -> None:
    pool = BoundedExecutor(worker_count=5, queue_capacity=5, thread_name_prefix="source-data")
    lanes = SourceLaneScheduler(pool)
    intraday = BlockingIntradayClient()
    service = BuildMarketService(
        StaticGateway((BuildMarketQuote(),)),
        StaticHistoryClient(),
        FeatureBuilder(NEWS_POLICY, TAIL_POLICY, MARKET_REGIME_POLICY, LONG_POLICY, FEATURE_WEIGHT_POLICY),
        intraday_client=intraday,
        intraday_workers=1,
        intraday_batch_timeout_seconds=0.01,
        worker_pool=pool,
        source_lanes=lanes,
    )
    pool.start()

    started = time.monotonic()
    try:
        result = service.fetch_candidate_features(
            ("600001",),
            AFTERNOON,
            include_intraday_tail=True,
        )
        elapsed = time.monotonic() - started
    finally:
        intraday.release.set()
        lanes.stop(wait=True, timeout_seconds=1.0)
        pool.stop(wait=True, cancel_futures=True)

    assert elapsed < 0.5
    assert result[0].values["tail_return_30m"] is None
    assert service.health()["intraday_tail_last_error"] == "intraday_batch_deadline"


def test_intraday_lane_queue_wait_cannot_restart_request_deadline(monkeypatch) -> None:
    pool = BoundedExecutor(worker_count=2, queue_capacity=2, thread_name_prefix="test-intraday-deadline")
    lanes = SourceLaneScheduler(pool)
    monotonic = MutableMonotonic()
    intraday = StaticIntradayClient(BuildTailMinuteBars())
    submit = lanes.submit

    def submit_after_queue_wait(source, identity, observed_at, function, *args, **kwargs):
        def delayed():
            monotonic.value += 1.0
            return function(*args, **kwargs)

        return submit(source, identity, observed_at, delayed)

    monkeypatch.setattr(lanes, "submit", submit_after_queue_wait)
    service = BuildMarketService(
        StaticGateway((BuildMarketQuote(),)),
        StaticHistoryClient(),
        FeatureBuilder(NEWS_POLICY, TAIL_POLICY, MARKET_REGIME_POLICY, LONG_POLICY, FEATURE_WEIGHT_POLICY),
        intraday_client=intraday,
        intraday_batch_timeout_seconds=0.01,
        worker_pool=pool,
        source_lanes=lanes,
        monotonic=monotonic,
    )
    pool.start()
    try:
        service.refresh_intraday_tail(("600001",), AFTERNOON)
    finally:
        lanes.stop(wait=True, timeout_seconds=1.0)
        pool.stop(wait=True, cancel_futures=True)

    assert intraday.calls == []
    assert service.health()["intraday_tail_last_error"] == "intraday_batch_deadline"
    assert service.health()["intraday_tail_coverage_ratio"] == 0.0


def test_timed_out_intraday_lane_cannot_mutate_caller_restrictions_after_return() -> None:
    runtime = LoadRuntimeSettings(Path(__file__).parents[4] / "config" / "runtime.json")
    measured_at = AFTERNOON + timedelta(seconds=91)
    cache: BoundedLruCache[object] = BoundedLruCache(
        runtime.market_data.cache_policy,
        cadence_seconds=runtime.pipeline.cadence_seconds,
        wall_clock=lambda: measured_at,
    )
    pool = BoundedExecutor(worker_count=5, queue_capacity=5, thread_name_prefix="source-data")
    lanes = SourceLaneScheduler(pool)
    service = BuildMarketService(
        StaticGateway((BuildMarketQuote(),)),
        StaticHistoryClient(),
        FeatureBuilder(NEWS_POLICY, TAIL_POLICY, MARKET_REGIME_POLICY, LONG_POLICY, FEATURE_WEIGHT_POLICY),
        intraday_client=StaticIntradayClient(BuildTailMinuteBars()),
        intraday_workers=1,
        intraday_batch_timeout_seconds=0.01,
        worker_pool=pool,
        source_lanes=lanes,
        cache=cache,
        source_contracts=runtime.market_data.source_contracts,
        config_version=runtime.config_version,
        wall_clock=lambda: measured_at,
    )
    pool.start()
    service.intraday._batch_timeout_seconds = 1.0
    service.intraday.load(("600001",), AFTERNOON)
    service.intraday._entries["600001"] = replace(service.intraday._entries["600001"], expires_at=-1.0)
    service.intraday._batch_timeout_seconds = 0.01
    blocking = BlockingIntradayClient()
    service.intraday._client = blocking

    class TrackingRestrictions(dict[str, set[str]]):
        def __init__(self) -> None:
            super().__init__()
            self.mutation_threads: list[str] = []

        def setdefault(self, key: str, default: set[str] | None = None) -> set[str]:
            self.mutation_threads.append(threading.current_thread().name)
            return super().setdefault(key, default or set())

    restrictions = TrackingRestrictions()
    try:
        result = service.intraday.load(
            ("600001",),
            AFTERNOON,
            action_restrictions=restrictions,
        )
        blocking.release.set()
        lanes.stop(wait=True, timeout_seconds=1.0)
    finally:
        blocking.release.set()
        lanes.stop(wait=True, timeout_seconds=1.0)
        pool.stop(wait=True, cancel_futures=True)
        cache.stop()

    assert result == {}
    assert restrictions == {}
    assert restrictions.mutation_threads == []


def test_source_lane_cancels_queued_intraday_io_after_batch_timeout() -> None:
    pool = BoundedExecutor(worker_count=5, queue_capacity=5, thread_name_prefix="source-data")
    lanes = SourceLaneScheduler(pool)
    intraday = StaticIntradayClient(())
    service = BuildMarketService(
        StaticGateway((BuildMarketQuote(),)),
        StaticHistoryClient(),
        FeatureBuilder(NEWS_POLICY, TAIL_POLICY, MARKET_REGIME_POLICY, LONG_POLICY, FEATURE_WEIGHT_POLICY),
        intraday_client=intraday,
        intraday_workers=1,
        intraday_batch_timeout_seconds=0.01,
        worker_pool=pool,
        source_lanes=lanes,
    )
    occupied = threading.Event()
    release = threading.Event()

    def occupy_intraday_lane() -> None:
        occupied.set()
        assert release.wait(1.0)

    pool.start()
    running = lanes.submit(
        "eastmoney_intraday",
        "occupied",
        AFTERNOON - timedelta(seconds=1),
        occupy_intraday_lane,
    )
    assert occupied.wait(1.0)

    try:
        result = service.intraday.load(("600001",), AFTERNOON)
        release.set()
        running.result(timeout=1.0)
    finally:
        release.set()
        lanes.stop(wait=True, timeout_seconds=1.0)
        pool.stop(wait=True, cancel_futures=True)

    assert result == {}
    assert intraday.calls == []
    assert lanes.status().lanes["eastmoney"].pending is False
