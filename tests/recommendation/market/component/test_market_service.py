from __future__ import annotations

from tests.helpers.shared.configuration import SQLitePolicyFixture

import sqlite3
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from unittest.mock import Mock

import pytest

from tests.helpers.recommendation.market_data import (
    AFTERNOON,
    FEATURE_WEIGHT_POLICY,
    LONG_POLICY,
    MARKET_REGIME_POLICY,
    NEWS_POLICY,
    NOW,
    TAIL_POLICY,
    BlockingMarketClient,
    BoundedExecutor,
    BoundedLruCache,
    CountingHistoryClient,
    CountingMarketClient,
    FailFirstTencentClient,
    FailingMarketClient,
    FeatureBuilder,
    LoadRuntimeSettings,
    MarketDataGateway,
    MarketDataUnavailableError,
    MarketQuote,
    MutableMonotonic,
    Path,
    SequenceMarketClient,
    StaticGateway,
    StaticGatewayWithSeparateQuotes,
    StaticHistoryClient,
    StaticMarketClient,
    StaticTencentClient,
    ThreadRecordingGateway,
    ThreadRecordingHistoryClient,
    BuildHistoryBars,
    BuildHistoryPriceBasis,
    BuildMarketQuote,
    BuildMarketService,
    BuildTailMinuteBars,
    datetime,
    threading,
    time,
    timedelta,
)
from trader.download.application.read_published_history import ReadPublishedHistoryUseCase
from trader.download.infra.published_history_snapshot import SQLitePublishedHistorySnapshot
from trader.http_api.route_services import UnifiedWebServices
from trader.recommendation.application.pipeline.freeze_publish.draft_index import UnifiedFreezeDraftIndex
from trader.recommendation.application.pipeline.freeze_publish.event_stream import UnifiedFreezeEventStream
from trader.recommendation.application.pipeline.freeze_publish.read_only_queries import UnifiedFreezeQueries
from trader.recommendation.application.pipeline.freeze_publish.snapshot_publisher import UnifiedFreezeIndex
from trader.recommendation.application.ports.market_data import MarketDataPendingError
from trader.recommendation.application.runtime.round_inputs import ProfileRoundInputs, RoundInputCancelled, RoundInputs
from trader.recommendation.domain.evidence.pipeline import SourceHealthState
from trader.recommendation.infra.market_data.published_references import PublishedReferences
from tests.helpers.shared.reference_fixtures import PreparedFixture
from trader.infra.settings.models import HistoryPreloadSettings
from trader.recommendation.infra.market_data.company_eligibility import CompanyEligibility
from trader.recommendation.infra.market_data.published_history_cache import PublishedHistoryCache
from trader.recommendation.infra.market_data.shared_history_projection import SharedHistoryProjection
from trader.web import CreateApp


def test_shared_profiles_keep_the_previous_market_cut_on_failure_and_recover() -> None:
    profiles = ("v1", "v2", "v3", "v5")
    current = NOW
    quote = replace(BuildMarketQuote(), source="tencent")
    fallback = replace(quote, source="sina", source_time=NOW + timedelta(seconds=1),
                       received_time=NOW + timedelta(seconds=1), data_version="backup")
    restored = replace(quote, source_time=NOW + timedelta(seconds=33),
                       received_time=NOW + timedelta(seconds=33), data_version="restored")
    primary = SequenceMarketClient(((quote,), RuntimeError(), RuntimeError(), RuntimeError(), (restored,)))
    backup = SequenceMarketClient(((fallback,), RuntimeError(), RuntimeError()))
    gateway = MarketDataGateway(
        primary, backup, StaticTencentClient(()), minimum_market_rows=1,
        circuit_breaker_failures=5, circuit_breaker_seconds=60, wall_clock=lambda: current,
    )
    reference = PreparedFixture(NOW)
    services = {
        profile: BuildMarketService(
            gateway, CountingHistoryClient(BuildHistoryBars()),
            FeatureBuilder(NEWS_POLICY, TAIL_POLICY, MARKET_REGIME_POLICY, LONG_POLICY, FEATURE_WEIGHT_POLICY),
            published_references=PublishedReferences(
                lambda: reference, lambda: reference.identity, lambda _: (), max_age_seconds=86400,
            ),
            wall_clock=lambda: current,
        )
        for profile in profiles
    }
    with ThreadPoolExecutor(max_workers=4) as pool:
        previous = {}
        for seconds in (0, 1, 5, 32, 33):
            current = NOW + timedelta(seconds=seconds)
            deadline = time.monotonic() + 5.0
            inputs = RoundInputs(profiles, lambda: deadline - time.monotonic())
            futures = [
                pool.submit(
                    services[profile].fetch_market_feature_batch, current,
                    force=True, round_inputs=ProfileRoundInputs(profile, inputs),
                )
                for profile in profiles
            ]
            if seconds in (5, 32):
                errors = [future.exception(timeout=5) for future in futures]
                assert sum(isinstance(error, MarketDataUnavailableError) for error in errors) == 1
                assert sum(isinstance(error, RoundInputCancelled) for error in errors) == 3
                assert all(service.quotes.market_features() is previous[profile] for profile, service in services.items())
                continue
            batches = [future.result(timeout=5) for future in futures]
            for batch in batches:
                health = batch.dynamic_stage.snapshot.source_health
                assert batch.used_fallback is (seconds == 1)
                assert health.state is (SourceHealthState.DEGRADED if seconds == 1 else SourceHealthState.READY)
                assert health.source_count == (2 if seconds == 1 else 1)
                assert health.healthy_source_count == 1
                assert batch.raw_quotes[0].source_time == current
            previous = {profile: service.quotes.market_features() for profile, service in services.items()}
    assert (primary.calls, backup.calls) == (5, 3)


def test_status_exposes_cold_market_source_failures_safely_and_clears_on_success() -> None:
    private_error = "http_429 private-supplier-response"
    primary = SequenceMarketClient((RuntimeError(private_error), RuntimeError(private_error), (BuildMarketQuote(),)))
    backup = SequenceMarketClient(((), (BuildMarketQuote(),)))
    gateway = MarketDataGateway(
        primary, backup, StaticTencentClient(()), minimum_market_rows=1, circuit_breaker_failures=3,
        circuit_breaker_seconds=60, wall_clock=lambda: NOW,
    )
    service = BuildMarketService(
        gateway, StaticHistoryClient(),
        FeatureBuilder(NEWS_POLICY, TAIL_POLICY, MARKET_REGIME_POLICY, LONG_POLICY, FEATURE_WEIGHT_POLICY),
        eligibility=CompanyEligibility(Mock(read=Mock(return_value=())), read_only=True),
    )
    clock = Mock()
    clock.now.return_value = NOW
    queries = UnifiedFreezeQueries(UnifiedFreezeIndex(), UnifiedFreezeDraftIndex(), Mock(), clock)
    client = CreateApp(services=UnifiedWebServices(
        queries, UnifiedFreezeEventStream(), lambda: {"market_data": service.health()},
    )).test_client()

    with pytest.raises(MarketDataUnavailableError):
        gateway.fetch_market(force=True)
    response = client.get("/api/status")
    market = response.get_json()["market_data"]
    assert market["canonical_snapshot"]["status"] == "missing"
    assert market["sources"]["tencent_market"]["last_error_code"] == "rate_limited"
    assert market["sources"]["sina"]["last_error_code"] == "no_data"
    assert "private-supplier-response" not in response.get_data(as_text=True)

    gateway.fetch_market(force=True)
    sources = client.get("/api/status").get_json()["market_data"]["sources"]
    assert sources["tencent_market"]["last_error_code"] == "rate_limited"
    assert "last_error_code" not in sources["sina"]

    gateway.fetch_market(force=True)
    sources = client.get("/api/status").get_json()["market_data"]["sources"]
    assert "last_error_code" not in sources["tencent_market"]
    assert "last_error_code" not in sources["sina"]
    assert primary.calls == 3 and backup.calls == 2


def test_market_service_components_own_distinct_locks_and_facade_has_no_shared_lock() -> None:
    service = BuildMarketService(
        StaticGateway((BuildMarketQuote(),)),
        StaticHistoryClient(),
        FeatureBuilder(NEWS_POLICY, TAIL_POLICY, MARKET_REGIME_POLICY, LONG_POLICY, FEATURE_WEIGHT_POLICY),
    )

    component_locks = (
        service.quotes._lock,
        service.history._lock,
        service.research._lock,
        service.intraday._lock,
        service.references._lock,
    )

    assert len({id(lock) for lock in component_locks}) == len(component_locks)
    assert not hasattr(service, "_lock")


def test_initial_history_projection_defers_market_io(tmp_path, monkeypatch) -> None:
    gateway = StaticGateway((BuildMarketQuote(),))

    def fetch_market(**kwargs):
        raise AssertionError("market I/O must wait for the initial local projection")

    monkeypatch.setattr(gateway, "fetch_market", fetch_market)
    history = PublishedHistoryCache(
        ReadPublishedHistoryUseCase(SQLitePublishedHistorySnapshot(tmp_path / "history", sqlite_policy=SQLitePolicyFixture())),
        lookback_sessions=61,
        monotonic=time.monotonic,
        projection_owner=SharedHistoryProjection(ReadPublishedHistoryUseCase(SQLitePublishedHistorySnapshot(tmp_path / "history", sqlite_policy=SQLitePolicyFixture())), monotonic=time.monotonic, settings=HistoryPreloadSettings(warn_after_seconds=300.0)),
    )
    history.record_maintenance("loading", stage="reading_published_snapshot")
    service = BuildMarketService(
        gateway,
        StaticHistoryClient(),
        FeatureBuilder(NEWS_POLICY, TAIL_POLICY, MARKET_REGIME_POLICY, LONG_POLICY, FEATURE_WEIGHT_POLICY),
        published_history=history,
    )

    with pytest.raises(MarketDataPendingError, match="history_projection_loading"):
        service.fetch_market_features(NOW, force=True, deadline=NOW + timedelta(seconds=20))


@pytest.mark.parametrize("source_delay_seconds", (5, 20))
def test_market_stage_health_uses_completion_time_without_accepting_future_quotes(source_delay_seconds) -> None:
    received_at = NOW + timedelta(seconds=5)
    quote = replace(
        BuildMarketQuote(),
        source_time=NOW + timedelta(seconds=source_delay_seconds),
        received_time=received_at,
    )
    service = BuildMarketService(
        StaticGateway((quote,)),
        StaticHistoryClient(),
        FeatureBuilder(NEWS_POLICY, TAIL_POLICY, MARKET_REGIME_POLICY, LONG_POLICY, FEATURE_WEIGHT_POLICY),
        wall_clock=lambda: received_at,
    )

    batch = service.fetch_market_feature_batch(NOW, force=True)

    assert batch.dynamic_stage.snapshot.as_of == received_at
    expected = "ready" if source_delay_seconds == 5 else "unavailable"
    assert batch.dynamic_stage.snapshot.source_health.state.value == expected


@pytest.mark.parametrize(
    ("source_seconds", "received_seconds", "previous_close", "verified"),
    (
        (3, 5, 10.59, True), (5, 5, 10.59, True), (6, 5, 10.59, False),
        (7, 8, 10.59, False), (3, 5, 10.00, False),
    ),
)
def test_market_and_candidate_basis_use_actual_receipt_during_fetch(
    source_seconds, received_seconds, previous_close, verified,
):
    quote = replace(
        BuildMarketQuote(),
        previous_close=previous_close,
        source_time=NOW + timedelta(seconds=source_seconds),
        received_time=NOW + timedelta(seconds=received_seconds),
    )
    completed_at = NOW + timedelta(seconds=6)
    service = BuildMarketService(
        StaticGateway((quote,)),
        CountingHistoryClient(BuildHistoryBars(), price_anchors=BuildHistoryPriceBasis(10.59, 10.59).anchors),
        FeatureBuilder(NEWS_POLICY, TAIL_POLICY, MARKET_REGIME_POLICY, LONG_POLICY, FEATURE_WEIGHT_POLICY),
        wall_clock=lambda: completed_at,
    )
    market, = service.fetch_market_feature_batch(NOW, force=True).features
    candidate, = service.refresh_candidate_quotes((quote.code,), NOW, force=True)
    for feature in (market, candidate):
        assert feature.quote.source_time == quote.source_time
        assert feature.quote.received_time == quote.received_time
        assert feature.observed_at == NOW
        if verified:
            assert feature.optional_value("amount_median_20d") == 100_000_049.5
            assert feature.optional_value("ma20") is not None
        else:
            assert feature.model_history_quality.failure == "history_price_basis_unavailable"
            assert feature.optional_value("amount_median_20d") is None


@pytest.mark.parametrize(
    ("closing", "source_seconds", "received_seconds", "previous_close", "verified"),
    (
        (True, 3, 5, 10.59, True),
        (True, 6, 6, 10.59, True),
        (True, 6, 5, 10.59, False),
        (True, 7, 8, 10.59, False),
        (True, 3, 5, 10.00, False),
        (False, 3, 5, 10.59, False),
    ),
)
def test_close_rebuild_price_basis_uses_the_original_market_collection_cut(
    closing: bool, source_seconds: int, received_seconds: int, previous_close: float, verified: bool,
) -> None:
    requested = AFTERNOON.replace(hour=15, minute=0, second=30) if closing else NOW
    quote = replace(
        BuildMarketQuote(), previous_close=previous_close,
        source_time=requested + timedelta(seconds=source_seconds),
        received_time=requested + timedelta(seconds=received_seconds),
    )
    clock = requested + timedelta(seconds=6)
    service = BuildMarketService(
        StaticGateway((quote,)),
        CountingHistoryClient(BuildHistoryBars(), price_anchors=BuildHistoryPriceBasis(10.59, 10.59).anchors),
        FeatureBuilder(NEWS_POLICY, TAIL_POLICY, MARKET_REGIME_POLICY, LONG_POLICY, FEATURE_WEIGHT_POLICY),
        wall_clock=lambda: clock,
    )
    market, = service.fetch_market_feature_batch(requested, force=True).features
    clock += timedelta(seconds=30)
    captured: list[MarketQuote] = []
    rebuilt, = service.read_candidate_features((quote.code,), requested, observe_quotes=captured.extend)
    assert captured == [market.quote]
    assert rebuilt.observed_at == requested
    assert rebuilt.quote.source_time == quote.source_time and rebuilt.quote.received_time == quote.received_time
    if verified:
        assert rebuilt.optional_value("amount_median_20d") == market.optional_value("amount_median_20d") == 100_000_049.5
    else:
        assert rebuilt.model_history_quality is not None
        assert rebuilt.model_history_quality.failure == "history_price_basis_unavailable"
        assert rebuilt.optional_value("amount_median_20d") is None


@pytest.mark.parametrize(
    ("source", "contract"), (("tushare", "tushare-component"), ("unconfigured-source", None)),
)
def test_market_cache_identity_uses_only_configured_source_contract(source, contract) -> None:
    service = BuildMarketService(
        StaticGateway((BuildMarketQuote(),)),
        StaticHistoryClient(),
        FeatureBuilder(NEWS_POLICY, TAIL_POLICY, MARKET_REGIME_POLICY, LONG_POLICY, FEATURE_WEIGHT_POLICY),
    )

    identity = service.runner.cache_identity(
        "daily_history",
        source,
        "600001",
        {"code": "600001"},
        NOW,
    )

    assert identity.source == source
    assert identity.source_contract_version == contract


def test_long_quote_circuit_does_not_open_candidate_quote_circuit() -> None:
    quote = replace(BuildMarketQuote("600001"), source="tencent", data_version="tencent-targeted")
    tencent = FailFirstTencentClient((quote,))
    gateway = MarketDataGateway(
        FailingMarketClient(),
        StaticMarketClient((quote,)),
        tencent,
        minimum_market_rows=1,
        circuit_breaker_failures=1,
        circuit_breaker_seconds=60,
        wall_clock=lambda: NOW,
    )

    assert gateway.fetch_long_quotes(("600001",), observed_at=NOW).quotes == ()
    fetched = gateway.fetch_candidates(("600001",), observed_at=NOW)

    assert fetched[0].code == "600001"
    health = gateway.health().sources
    assert health["tencent_long"].circuit_open is True
    assert health["tencent"].circuit_open is False


def test_long_quotes_bypass_shared_cache_for_each_realtime_refresh() -> None:
    runtime = LoadRuntimeSettings(Path(__file__).parents[4] / "config" / "runtime.json")
    cache: BoundedLruCache[object] = BoundedLruCache(
        runtime.market_data.cache_policy,
        cadence_seconds=runtime.pipeline.cadence_seconds,
        wall_clock=lambda: NOW,
    )
    quote = replace(BuildMarketQuote("600001"), source="tencent", data_version="tencent-targeted")
    gateway = MarketDataGateway(
        FailingMarketClient(),
        StaticMarketClient((quote,)),
        StaticTencentClient((quote,)),
        minimum_market_rows=1,
        circuit_breaker_failures=3,
        circuit_breaker_seconds=60,
        cache=cache,
        source_contracts=runtime.market_data.source_contracts,
        config_version=runtime.config_version,
        wall_clock=lambda: NOW,
    )

    first = gateway.fetch_long_quotes(("600001",), observed_at=NOW).quotes
    second = gateway.fetch_long_quotes(("600001",), observed_at=NOW).quotes

    assert first[0].code == "600001"
    assert second[0].code == "600001"
    assert "long_quotes" not in cache.status().datasets


def test_final_refresh_bypasses_fresh_cache_but_remains_single_flight() -> None:
    runtime = LoadRuntimeSettings(Path(__file__).parents[4] / "config" / "runtime.json")
    # This checks sharing a final refresh; scheduling pressure must not turn it
    # into an incidental 100 ms deadline-expiration test.
    final_at = AFTERNOON - timedelta(seconds=2)
    cache: BoundedLruCache[object] = BoundedLruCache(
        runtime.market_data.cache_policy,
        cadence_seconds=runtime.pipeline.cadence_seconds,
        wall_clock=lambda: final_at,
    )
    eastmoney = BlockingMarketClient(
        (replace(BuildMarketQuote(), source="eastmoney", source_time=final_at, received_time=final_at),)
    )
    sina = CountingMarketClient((replace(BuildMarketQuote(), source="sina", source_time=final_at, received_time=final_at),))
    gateway = MarketDataGateway(
        eastmoney,
        sina,
        StaticTencentClient(()),
        minimum_market_rows=1,
        circuit_breaker_failures=3,
        circuit_breaker_seconds=60,
        cache=cache,
        source_contracts=runtime.market_data.source_contracts,
        config_version=runtime.config_version,
        wall_clock=lambda: final_at,
    )
    eastmoney.release.set()
    assert gateway.fetch_market(observed_at=final_at).quotes
    eastmoney.release.clear()
    eastmoney.started.clear()
    results: list[tuple[MarketQuote, ...]] = []
    threads = [
        threading.Thread(
            target=lambda: results.append(
                gateway.fetch_market(
                    observed_at=final_at,
                    force=True,
                    deadline=AFTERNOON,
                ).quotes
            )
        )
        for _ in range(2)
    ]

    try:
        for thread in threads:
            thread.start()
        assert eastmoney.started.wait(1.0)
        time.sleep(0.02)
    finally:
        eastmoney.release.set()
        for thread in threads:
            thread.join(1.0)

    assert len(results) == 2
    assert eastmoney.calls == 2
    assert sina.calls == 0


def test_stale_intraday_and_missing_published_research_remain_observe_only() -> None:
    runtime = LoadRuntimeSettings(Path(__file__).parents[4] / "config" / "runtime.json")
    measured_at = AFTERNOON + timedelta(seconds=91)
    cache: BoundedLruCache[object] = BoundedLruCache(
        runtime.market_data.cache_policy,
        cadence_seconds=runtime.pipeline.cadence_seconds,
        wall_clock=lambda: measured_at,
    )
    quote = replace(BuildMarketQuote(), source_time=measured_at, received_time=measured_at)
    service = BuildMarketService(
        StaticGateway((quote,)),
        CountingHistoryClient(BuildHistoryBars(), price_anchors=BuildHistoryPriceBasis(10.59, 10.59).anchors),
        FeatureBuilder(NEWS_POLICY, TAIL_POLICY, MARKET_REGIME_POLICY, LONG_POLICY, FEATURE_WEIGHT_POLICY),
        cache=cache,
        source_contracts=runtime.market_data.source_contracts,
        config_version=runtime.config_version,
        wall_clock=lambda: measured_at,
    )
    service.quotes.update_candidate_quotes((quote,))
    service.history.load((quote.code,))
    intraday = tuple(
        replace(
            bar,
            source_time=bar.source_time - timedelta(seconds=91),
            received_time=bar.received_time - timedelta(seconds=91),
        )
        for bar in BuildTailMinuteBars()
    )
    cache.put(
        service.runner.cache_identity(
            "intraday_minutes",
            "eastmoney",
            quote.code,
            {"code": quote.code, "scale_minutes": 1, "adjust": "none"},
            measured_at,
        ),
        intraday,
        data_version="intraday-old",
        source_time=measured_at - timedelta(seconds=91),
    )

    features = service.read_candidate_features(
        (quote.code,),
        measured_at,
        include_intraday_tail=True,
        include_structured_research=False,
    )

    assert features[0].quote.execution_restrictions == (
        "intraday_data_degraded",
        "research_data_degraded",
    )
    assert features[0].history_days == 60
    assert all(item.evidence_id != "news-old" for item in features[0].evidence)


def test_feature_market_data_health_reports_bounded_quote_age_summaries() -> None:
    measured_at = NOW + timedelta(seconds=31)
    service = BuildMarketService(
        StaticGateway((BuildMarketQuote(),)),
        StaticHistoryClient(),
        FeatureBuilder(NEWS_POLICY, TAIL_POLICY, MARKET_REGIME_POLICY, LONG_POLICY, FEATURE_WEIGHT_POLICY),
        wall_clock=lambda: measured_at,
    )
    service.fetch_market_features(NOW)
    service.refresh_candidate_quotes(("600001",), NOW)

    health = service.health()

    assert health["market_quote_age"] == {
        "sample_count": 1,
        "p50_seconds": 31.0,
        "p95_seconds": 31.0,
        "maximum_seconds": 31.0,
        "latest_source_time": NOW.isoformat(),
    }
    assert health["candidate_quote_age"]["maximum_seconds"] == 31.0
    assert health["candidate_quote_latest_source"] == "fixture"


class _UnlistedCompanyFailure(RuntimeError):
    pass


@pytest.mark.parametrize(("failure_type", "expected"), (
    (OSError, "company_snapshot:OSError"),
    (RuntimeError, "company_snapshot:RuntimeError"),
    (ValueError, "company_snapshot:ValueError"),
    (TypeError, "company_snapshot:TypeError"),
    (FileNotFoundError, "company_snapshot:FileNotFoundError"),
    (PermissionError, "company_snapshot:PermissionError"),
    (TimeoutError, "company_snapshot:TimeoutError"),
    (_UnlistedCompanyFailure, "company_snapshot_unavailable"),
))
def test_company_preload_failure_reaches_http_as_a_finite_error_code(failure_type, expected, monkeypatch) -> None:
    class FailedPublishedEvidence:
        def publication_version(self):
            raise failure_type("private-company-payload")

        def visit(self, codes, consume, *, cancel_requested=None):
            raise AssertionError("failed publication must not read company rows")

    service = BuildMarketService(
        StaticGateway((BuildMarketQuote(),)),
        StaticHistoryClient(),
        FeatureBuilder(NEWS_POLICY, TAIL_POLICY, MARKET_REGIME_POLICY, LONG_POLICY, FEATURE_WEIGHT_POLICY),
        company_evidence_reader=FailedPublishedEvidence(),
    )
    status = service.research.status()
    assert status.planned_count == status.unavailable_count == 1
    assert status.entries == status.error_count == 0
    assert status.last_error == f"company_snapshot:{failure_type.__name__}"
    clock = Mock()
    clock.now.return_value = NOW
    queries = UnifiedFreezeQueries(UnifiedFreezeIndex(), UnifiedFreezeDraftIndex(), Mock(), clock)
    app = CreateApp(services=UnifiedWebServices(
        queries,
        UnifiedFreezeEventStream(),
        lambda: {"market_data": service.health()},
    ))

    def forbidden(*args, **kwargs):
        raise AssertionError("HTTP company diagnostics must not access a database")

    monkeypatch.setattr("sqlite3.connect", forbidden)
    response = app.test_client().get("/api/status")

    assert response.status_code == 200
    source = response.get_json()["market_data"]["sources"]["company_evidence"]
    assert source["last_error_code"] == expected
    assert source["planned_count"] == 1 and source["success_count"] == 0
    assert source["error_count"] == 0
    assert "last_error" not in source
    assert "private-company-payload" not in response.get_data(as_text=True)
    assert "_UnlistedCompanyFailure" not in response.get_data(as_text=True)


@pytest.mark.parametrize("stage", ("before", "visit", "after"))
@pytest.mark.parametrize("chained", (False, True))
def test_company_preload_logs_only_the_failed_stage_and_exception_categories(stage, chained, caplog) -> None:
    class Reader:
        def __init__(self):
            self.versions = 0
            self.visits = 0

        def fail(self):
            if chained:
                try:
                    raise sqlite3.OperationalError("private-company-payload /private/company.sqlite3")
                except sqlite3.OperationalError as exc:
                    raise RuntimeError("private-company-payload") from exc
            raise RuntimeError("private-company-payload")

        def publication_version(self):
            self.versions += 1
            if stage == "before" or (stage == "after" and self.versions == 2):
                self.fail()
            return "publication"

        def visit(self, codes, consume, *, cancel_requested=None):
            self.visits += 1
            if stage == "visit":
                self.fail()

    reader = Reader()
    service = BuildMarketService(
        StaticGateway((BuildMarketQuote(),)),
        StaticHistoryClient(),
        FeatureBuilder(NEWS_POLICY, TAIL_POLICY, MARKET_REGIME_POLICY, LONG_POLICY, FEATURE_WEIGHT_POLICY),
        company_evidence_reader=reader,
    )
    status = service.research.status()
    assert status.entries == 0
    assert status.last_error == "company_snapshot:RuntimeError"
    warnings = [record for record in caplog.records if record.name.endswith("published_company_research")]
    assert len(warnings) == 1
    assert warnings[0].getMessage() == (
        f"company preload read failed stage={stage} error_type=RuntimeError "
        f"cause_type={'OperationalError' if chained else 'none'}"
    )
    assert "private-company-payload" not in caplog.text
    assert "/private/company.sqlite3" not in caplog.text
    expected_versions = 2 if stage == "after" else 1
    expected_visits = 0 if stage == "before" else 1
    assert (reader.versions, reader.visits) == (expected_versions, expected_visits)
    service.research.initialize(("600001",), cancelled=lambda: False)
    assert (reader.versions, reader.visits) == (expected_versions, expected_visits)


def test_company_preload_cancellation_is_not_logged_as_a_read_failure(caplog) -> None:
    class Reader:
        def publication_version(self):
            return "publication"

        def visit(self, codes, consume, *, cancel_requested=None):
            raise InterruptedError("private-company-payload")

    service = BuildMarketService(
        StaticGateway((BuildMarketQuote(),)),
        StaticHistoryClient(),
        FeatureBuilder(NEWS_POLICY, TAIL_POLICY, MARKET_REGIME_POLICY, LONG_POLICY, FEATURE_WEIGHT_POLICY),
        company_evidence_reader=Reader(),
    )
    assert service.research.status().last_error == "company_preload_deadline"
    assert not [record for record in caplog.records if record.name.endswith("published_company_research")]


@pytest.mark.parametrize(("reason", "expected"), (
    ("", None),
    ("company_not_loaded", "company_not_loaded"),
    ("company_population_unavailable", "company_population_unavailable"),
    ("company_preload_cancelled", "company_preload_cancelled"),
    ("company_preload_deadline", "company_preload_deadline"),
    ("company_preload_capacity", "company_preload_capacity"),
    ("company_publication_changed", "company_publication_changed"),
    ("company_financial_scoring_read_failed", "company_financial_scoring_read_failed"),
    ("company_snapshot:missing", "company_snapshot:missing"),
    ("company_snapshot:sqlite_schema_unsupported", "company_snapshot:sqlite_schema_unsupported"),
    ("company_snapshot:sqlite_required_row_missing", "company_snapshot:sqlite_required_row_missing"),
    ("company_snapshot:sqlite_integrity_failed", "company_snapshot:sqlite_integrity_failed"),
    ("company_snapshot:private-company-payload", "company_snapshot_unavailable"),
    ("private-company-payload", "company_snapshot_unavailable"),
))
def test_company_health_exposes_only_known_preload_error_codes(reason, expected, monkeypatch) -> None:
    service = BuildMarketService(
        StaticGateway((BuildMarketQuote(),)),
        StaticHistoryClient(),
        FeatureBuilder(NEWS_POLICY, TAIL_POLICY, MARKET_REGIME_POLICY, LONG_POLICY, FEATURE_WEIGHT_POLICY),
    )
    status = replace(service.research.status(), last_error=reason, financial_scoring_observation_count=2)
    monkeypatch.setattr(service.research, "status", lambda: status)

    source = service.health()["sources"]["company_evidence"]

    assert source["last_error_code"] == expected
    assert source["financial_scoring_observation_count"] == 2
    assert "last_error" not in source


def test_candidate_quote_cache_retains_all_1080_distinct_quotes_in_order() -> None:
    service = BuildMarketService(
        StaticGateway((BuildMarketQuote(),)),
        StaticHistoryClient(),
        FeatureBuilder(NEWS_POLICY, TAIL_POLICY, MARKET_REGIME_POLICY, LONG_POLICY, FEATURE_WEIGHT_POLICY),
    )
    quotes = tuple(
        replace(
            BuildMarketQuote(),
            code=f"{600000 + offset:06d}",
            data_version=f"candidate-{offset:04d}",
        )
        for offset in range(1080)
    )

    service.quotes.update_candidate_quotes(quotes)

    codes = tuple(quote.code for quote in quotes)
    assert tuple(quote.code for quote in service.quotes.candidate_snapshot(codes)) == codes


def test_candidate_quote_health_age_only_covers_the_latest_candidate_cycle() -> None:
    fresh = BuildMarketQuote()
    measured_at = NOW + timedelta(seconds=1)
    service = BuildMarketService(
        StaticGateway((fresh,)),
        StaticHistoryClient(),
        FeatureBuilder(NEWS_POLICY, TAIL_POLICY, MARKET_REGIME_POLICY, LONG_POLICY, FEATURE_WEIGHT_POLICY),
        wall_clock=lambda: measured_at,
    )
    old_quotes = tuple(
        replace(
            fresh,
            code=f"{601000 + offset:06d}",
            source_time=NOW - timedelta(minutes=10),
            received_time=NOW - timedelta(minutes=10),
            data_version=f"old-candidate-{offset:04d}",
        )
        for offset in range(1080)
    )
    service.quotes.update_candidate_quotes(old_quotes)

    service.refresh_candidate_quotes((fresh.code,), NOW)

    health = service.health()
    assert health["candidate_quote_cache_entries"] == 1080
    assert health["candidate_quote_age"] == {
        "sample_count": 1,
        "p50_seconds": 1.0,
        "p95_seconds": 1.0,
        "maximum_seconds": 1.0,
        "latest_source_time": NOW.isoformat(),
    }


def test_feature_service_current_quote_index_prefers_latest_targeted_quote() -> None:
    market_quote = BuildMarketQuote()
    targeted_quote = replace(
        market_quote,
        price=15.0,
        pct_change=8.0,
        source="tencent",
        source_time=NOW + timedelta(seconds=5),
        received_time=NOW + timedelta(seconds=5),
        data_version="targeted-refresh",
    )
    service = BuildMarketService(
        StaticGatewayWithSeparateQuotes((market_quote,), (targeted_quote,)),
        StaticHistoryClient(),
        FeatureBuilder(NEWS_POLICY, TAIL_POLICY, MARKET_REGIME_POLICY, LONG_POLICY, FEATURE_WEIGHT_POLICY),
    )
    service.fetch_market_features(NOW)
    service.refresh_candidate_quotes(("600001",), NOW + timedelta(seconds=5))

    quotes = service.current_quotes(("600001", "600999"))

    assert tuple(quotes) == ("600001",)
    assert quotes["600001"].price == 15.0
    assert quotes["600001"].pct_change == 8.0
    assert quotes["600001"].source == "tencent"
    assert quotes["600001"].data_version == "targeted-refresh"


def test_feature_service_current_quote_index_reads_canonical_quote_before_feature_commit() -> None:
    canonical_quote = replace(
        BuildMarketQuote(),
        price=14.0,
        pct_change=6.0,
        data_version="canonical-snapshot",
    )
    service = BuildMarketService(
        StaticGateway((canonical_quote,)),
        StaticHistoryClient(),
        FeatureBuilder(NEWS_POLICY, TAIL_POLICY, MARKET_REGIME_POLICY, LONG_POLICY, FEATURE_WEIGHT_POLICY),
    )

    quotes = service.current_quotes(("600001",))

    assert quotes["600001"].price == 14.0
    assert quotes["600001"].pct_change == 6.0
    assert quotes["600001"].data_version == "canonical-snapshot"


def test_market_service_uses_injected_runtime_data_pool_for_market_gateway() -> None:
    pool = BoundedExecutor(worker_count=1, queue_capacity=8, thread_name_prefix="shared-data")
    history = ThreadRecordingHistoryClient(BuildHistoryBars(), price_anchors=BuildHistoryPriceBasis(10.59, 10.59).anchors)
    gateway = ThreadRecordingGateway((BuildMarketQuote(), BuildMarketQuote(code="600002")))
    service = BuildMarketService(
        gateway,
        history,
        FeatureBuilder(NEWS_POLICY, TAIL_POLICY, MARKET_REGIME_POLICY, LONG_POLICY, FEATURE_WEIGHT_POLICY),
        worker_pool=pool,
        history_workers=2,
    )
    pool.start()
    try:
        features = service.fetch_market_features(NOW)
    finally:
        pool.stop()

    assert len(features) == 2
    assert gateway.thread_names and all(name.startswith("shared-data") for name in gateway.thread_names)
    assert not any(thread.name.startswith("shared-data") for thread in threading.enumerate())


def test_degraded_candidate_cache_is_observe_only_without_rewriting_source_time() -> None:
    runtime = LoadRuntimeSettings(Path(__file__).parents[4] / "config" / "runtime.json")
    monotonic = MutableMonotonic()

    def wall_clock() -> datetime:
        return NOW + timedelta(seconds=monotonic.value)

    cache: BoundedLruCache[object] = BoundedLruCache(
        runtime.market_data.cache_policy,
        cadence_seconds=runtime.pipeline.cadence_seconds,
        monotonic=monotonic,
        wall_clock=wall_clock,
    )
    quote = replace(BuildMarketQuote(), source="tencent_market")
    gateway = MarketDataGateway(
        StaticMarketClient((quote,)),
        StaticMarketClient((replace(quote, source="sina"),)),
        StaticTencentClient((replace(quote, source="tencent"),)),
        minimum_market_rows=1,
        circuit_breaker_failures=3,
        circuit_breaker_seconds=60,
        cache=cache,
        source_contracts=runtime.market_data.source_contracts,
        config_version=runtime.config_version,
        monotonic=monotonic,
        wall_clock=wall_clock,
    )
    gateway.fetch_market(observed_at=NOW)
    gateway.fetch_candidates(("600001",), observed_at=NOW)
    monotonic.value = 30.001

    result = gateway.fetch_candidates(("600001",), observed_at=wall_clock())

    snapshot = gateway.canonical_snapshot()
    assert result[0].source_time == NOW
    assert "market_data_degraded" in result[0].execution_restrictions
    assert snapshot is not None
    assert "tencent:cache_degraded" in snapshot.degraded_reasons


pytestmark = [pytest.mark.slow_supplier]
