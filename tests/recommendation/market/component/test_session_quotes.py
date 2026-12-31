from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta
from itertools import count
from pathlib import Path
from time import monotonic
from zoneinfo import ZoneInfo

import pytest

from tests.helpers.download.company_resources import SQLiteCompanyFactsIndexFixture
from tests.helpers.recommendation.configuration import HardFilterPolicyFixture
from tests.helpers.recommendation.market_data import (
    AFTERNOON,
    FEATURE_WEIGHT_POLICY,
    LONG_POLICY,
    MARKET_REGIME_POLICY,
    NEWS_POLICY,
    NOW,
    TAIL_POLICY,
    BuildMarketQuote,
    BuildMarketService,
    CountingHistoryClient,
    CountingMarketClient,
    FeatureBuilder,
    SequenceMarketClient,
    StaticIntradayClient,
    replace,
)
from tests.helpers.shared.reference_fixtures import PreparedFixture
from trader.download.application.company_exclusions import PublishCompanyExclusions
from trader.infra.settings import LoadRuntimeSettings
from trader.recommendation.application.long_runtime import LongRuntime, LongRuntimeDependencies
from trader.recommendation.application.pipeline.dynamic_market.market_snapshot_service import DynamicSourceHealth
from trader.recommendation.application.pipeline.freeze_publish.snapshot_publisher import UnifiedFreezeIndex
from trader.recommendation.application.ports.long import LongRefreshRequest
from trader.recommendation.application.ports.market_data import MarketDataDeadlineExceededError, TargetedQuotes
from trader.recommendation.application.runtime.cadence import CadencePlanner, CadencePolicy
from trader.recommendation.application.runtime.round_inputs import ProfileRoundInputs, RoundInputs
from trader.recommendation.domain.candidate.filters import LevelOneFilterRules
from trader.recommendation.domain.market.eligibility import EligibilityFactsFromQuote
from trader.recommendation.domain.market.quote_freshness import DEFAULT_QUOTE_SESSION_TIMES, QuoteSessionTimes
from trader.recommendation.domain.publication.freeze_identity import LongProjection
from trader.recommendation.domain.publication.long_groups import LongGroupDefinition, LongWatchItemDefinition
from trader.recommendation.domain.publication.models import Strategy
from trader.recommendation.domain.publication.preview import PreviewContext
from trader.recommendation.infra.market_data.company_eligibility import CompanyEligibility
from trader.recommendation.infra.market_data.gateway import MarketDataGateway
from trader.recommendation.infra.market_data.long_review import LongReviewSource
from trader.recommendation.infra.market_data.published_references import PublishedReferences
from trader.recommendation.infra.normalization.merge import ObservationFromQuote

_SHANGHAI = ZoneInfo("Asia/Shanghai")


class _DirectedQuotes:
    def __init__(self, quotes):
        self.quotes = quotes
        self.calls = 0

    def fetch_quotes(self, codes, *, timeout_seconds=None, cancel_event=None):
        self.calls += 1
        return tuple(quote for quote in self.quotes if quote.code in codes)


def _gateway(at, source, *, market=None, quote_sessions=DEFAULT_QUOTE_SESSION_TIMES):
    quote = replace(BuildMarketQuote(), source_time=source, received_time=max(at[0], source))
    market = CountingMarketClient((quote,)) if market is None else market
    directed = _DirectedQuotes((quote,))
    backup = CountingMarketClient((quote,))
    gateway = MarketDataGateway(
        market, backup, directed, minimum_market_rows=1,
        circuit_breaker_failures=3, circuit_breaker_seconds=60, wall_clock=lambda: at[0],
        quote_sessions=quote_sessions,
    )
    return gateway, market, backup, directed


@pytest.fixture
def directed_market(tmp_path):
    previous = AFTERNOON - timedelta(seconds=1)
    gateway, _, _, directed = _gateway([AFTERNOON], previous)
    directed.quotes = (replace(
        BuildMarketQuote(), source="tencent", data_version="issuer:new", source_time=AFTERNOON,
        received_time=AFTERNOON, name="*ST测试", is_st=True, is_suspended=True, price=0.0,
    ),)
    gateway.update_reference_observations((replace(
        ObservationFromQuote(directed.quotes[0], source="exchange", observed_at=AFTERNOON),
        fields={"board": "main", "exchange": "SSE"}, data_version="board:other",
    ),))
    reference = PreparedFixture(NOW)
    reference = replace(reference, st_evidence=(replace(reference.st_evidence[0], status="unknown"),))
    references = PublishedReferences(lambda: reference, lambda: reference.identity, lambda _: (), max_age_seconds=86400)
    eligibility = CompanyEligibility(
        PublishCompanyExclusions(SQLiteCompanyFactsIndexFixture(tmp_path / "company_facts.sqlite3"))
    )
    minutes = StaticIntradayClient(())
    history = CountingHistoryClient(())

    def service():
        return BuildMarketService(
            gateway, history,
            FeatureBuilder(NEWS_POLICY, TAIL_POLICY, MARKET_REGIME_POLICY, LONG_POLICY, FEATURE_WEIGHT_POLICY),
            published_references=references, eligibility=eligibility,
            intraday_client=minutes, wall_clock=lambda: AFTERNOON,
        )

    return service, gateway, directed, minutes, history


@pytest.mark.parametrize(
    "name,is_st,price,suspended,excluded",
    [
        ("*ST测试", True, 0.0, True, True),
        ("*ST测试", False, None, True, True),
        ("*ＳＴ测试", False, None, True, True),
        ("ＳＴ测试", False, 12.0, False, True),
        ("测试股份", True, None, False, True),
        ("测试退", False, 0.0, True, True),
        ("*ST测试", True, 12.0, False, True),
        ("测试股份", False, 0.0, True, False),
        ("测试股份", False, 12.0, False, False),
    ],
)
def test_directed_issuer_warning_precedes_history_and_minutes(
    directed_market, name, is_st, price, suspended, excluded,
):
    build, gateway, directed, minutes, history = directed_market
    service = build()
    old, = gateway.fetch_market(observed_at=AFTERNOON, force=True).quotes
    current = replace(directed.quotes[0], name=name, is_st=is_st, price=price, is_suspended=suspended)
    directed.quotes = (current,)
    codes = (current.code,)
    features = service.fetch_candidate_features(codes, AFTERNOON, include_intraday_tail=True)
    assert directed.calls == 1
    assert service.references.historical_st_eligibility().unknown_codes == codes
    assert service._static_pipeline.observe(AFTERNOON)[0].pending_count == 0
    assert service.eligibility.facts() == EligibilityFactsFromQuote(current, observed_at=AFTERNOON)
    assert service.eligibility.view(AFTERNOON).st_excluded_codes == (set(codes) if excluded else set())
    assert tuple(feature.quote.code for feature in features) == (() if excluded else codes)
    assert minutes.calls == ([] if excluded else list(codes))
    if excluded:
        assert not history.calls
    if not price:
        retained, = service.quotes.candidate_snapshot(codes)
        assert "market_data_degraded" in retained.execution_restrictions
        assert replace(retained, execution_restrictions=old.execution_restrictions) == old


@pytest.mark.parametrize("through_gateway", [True, False])
@pytest.mark.parametrize(
    "name,is_st,price,offset,expected",
    [
        ("*ST测试", False, 0.0, 0, "fail"),
        ("测试股份", True, None, 0, "fail"),
        ("测试退", False, None, 0, "fail"),
        ("*ST测试", True, 0.0, -301, "pending"),
        ("*ST测试", True, 0.0, 1, "pending"),
    ],
)
def test_long_review_uses_current_issuer_warning_without_replacing_price_or_short_term_eligibility(
    directed_market, monkeypatch, through_gateway, name, is_st, price, offset, expected,
):
    build, gateway, directed, _, _ = directed_market
    service = build()
    monkeypatch.setattr(service.history, "loaded_identity", service.history.input_identity, raising=False)
    old, = gateway.fetch_market(observed_at=AFTERNOON, force=True).quotes
    if not through_gateway:
        monkeypatch.setattr(service, "refresh_long_quotes", lambda *args, **kwargs: TargetedQuotes(directed.quotes))
    now = AFTERNOON.astimezone(_SHANGHAI)
    warning = replace(
        directed.quotes[0],
        name=name,
        is_st=is_st,
        price=price,
        source_time=now + timedelta(seconds=offset),
    )
    index = UnifiedFreezeIndex()
    runtime = LongRuntime(
        LongRuntimeDependencies(
            quotes=service,
            reviews=LongReviewSource(service, LONG_POLICY),
            index=index,
            now=lambda: now,
            next_sequence=count(1).__next__,
            quote_max_age_seconds=30,
        ),
        config_version="test-config",
        watchlist_version="test-list",
        items=(LongWatchItemDefinition(old.code, "测试股份", "设备", now.date(), 10.0),),
        groups=(LongGroupDefinition("设备", "low_price_potential", (old.code,)),),
    )
    for response, status in (((warning,), expected), ((), "pending")):
        directed.quotes = response
        runtime._execute(LongRefreshRequest(now, "afternoon_main", force=True))
        projection = index.snapshot(Strategy.LONG).current
        assert isinstance(projection, LongProjection)
        row, = projection.items
        if through_gateway:
            assert (row.quote_status, row.price, row.source_time) == ("retained", old.price, old.source_time)
        else:
            assert (row.quote_status, row.price, row.source_time) == ("missing", None, None)
        assert row.long_review is not None and row.long_review.status == status
        assert any("已确认 ST" in reason for reason in row.long_review.reasons) == (status == "fail")
        assert not service.eligibility.facts()

    def unavailable():
        raise OSError("company facts unavailable")

    monkeypatch.setattr(service.research, "replay_adoption", unavailable)
    directed.quotes = (warning,)
    runtime._execute(LongRefreshRequest(now, "afternoon_main", force=True))
    projection = index.snapshot(Strategy.LONG).current
    assert isinstance(projection, LongProjection)
    review = projection.items[0].long_review
    assert review is not None and review.status == expected and "复核资料暂不可用" in review.reasons


def test_suspended_st_shared_by_all_profiles_before_minute_union(directed_market):
    build, gateway, directed, minutes, history = directed_market
    gateway.fetch_market(observed_at=AFTERNOON, force=True)
    profiles = ("v1", "v2", "v3", "v5")
    services = {profile: build() for profile in profiles}
    deadline = monotonic() + 10
    inputs = RoundInputs(profiles, lambda: deadline - monotonic())

    def refresh(profile):
        round_inputs = ProfileRoundInputs(profile, inputs)
        service = services[profile]
        features = service.refresh_candidate_quotes(("600001",), AFTERNOON, round_inputs=round_inputs)
        result = service.refresh_intraday_tail(("600001",), AFTERNOON, round_inputs=round_inputs)
        return features, result.inputs

    with ThreadPoolExecutor(max_workers=4) as pool:
        assert tuple(pool.map(refresh, profiles)) == (((), ()),) * 4
    assert directed.calls == 1
    assert not history.calls and not minutes.calls


def test_topk_without_previous_price_still_excludes_st_before_minutes(directed_market):
    build, _, directed, minutes, history = directed_market
    service = build()
    assert not service.refresh_topk_quotes(("600001",), AFTERNOON)
    assert service.eligibility.view(AFTERNOON).st_excluded_codes == {"600001"}
    assert not service.refresh_intraday_tail(("600001",), AFTERNOON).inputs
    assert directed.calls == 1 and not minutes.calls and not history.calls


def test_cancelled_directed_issuer_warning_is_not_recorded(directed_market):
    _, gateway, directed, _, _ = directed_market
    with pytest.raises(MarketDataDeadlineExceededError, match="round_input_cancelled"):
        gateway.fetch_candidates(
            ("600001",), observed_at=AFTERNOON, cancelled=lambda: directed.calls > 0,
            record_exclusions=lambda *_: pytest.fail("cancelled evidence escaped the round"),
        )
    assert directed.calls == 1


@pytest.mark.parametrize("offset", (-301, 1))
def test_expired_or_future_issuer_warning_cannot_exclude_an_unknown_stock(directed_market, offset):
    build, gateway, directed, _, _ = directed_market
    service = build()
    gateway.fetch_market(observed_at=AFTERNOON, force=True)
    directed.quotes = (replace(directed.quotes[0], source_time=AFTERNOON + timedelta(seconds=offset)),)
    assert service.refresh_candidate_quotes(("600001",), AFTERNOON)
    assert directed.calls == 1 and not service.eligibility.facts()


@pytest.mark.parametrize("hour,minute,second", [(0, 0, 0), (9, 15, 0), (9, 29, 59)])
def test_trading_day_before_open_has_no_quote_requests_or_scheduled_acquisition(hour, minute, second):
    at = [datetime(2026, 11, 10, hour, minute, second, tzinfo=_SHANGHAI)]
    gateway, market, backup, directed = _gateway(at, at[0])
    assert gateway.fetch_market(observed_at=at[0], force=True).quotes == ()
    assert tuple(gateway.fetch_candidates(("600001",), observed_at=at[0], force=True)) == ()
    assert gateway.fetch_long_quotes(("600001",), observed_at=at[0], force=True).quotes == ()
    assert (market.calls, backup.calls, directed.calls) == (0, 0, 0)
    settings = LoadRuntimeSettings(Path("config/runtime.json"))
    planner = CadencePlanner(CadencePolicy.from_seconds(settings.pipeline.cadence_seconds), started_at=at[0])
    assert planner.plan(at[0], is_trading_day=True).tasks == ()
    assert planner.plan_score_after_input(at[0], is_trading_day=True) is None


@pytest.mark.parametrize("hour,minute,source_hour,source_minute", [(12, 30, 11, 30), (22, 0, 15, 0)])
def test_fixed_session_reuses_canonical_quotes_across_market_candidate_and_long(
    hour, minute, source_hour, source_minute,
):
    at = [datetime(2026, 11, 10, hour, minute, tzinfo=_SHANGHAI)]
    source = at[0].replace(hour=source_hour, minute=source_minute)
    gateway, market, backup, directed = _gateway(at, source)
    first = gateway.fetch_market(observed_at=at[0], force=True).quotes
    assert len(first) == 1
    for _ in range(3):
        assert gateway.fetch_market(observed_at=at[0], force=True).quotes == first
        assert tuple(gateway.fetch_candidates(("600001",), observed_at=at[0], force=True)) == first
        assert gateway.fetch_long_quotes(("600001",), observed_at=at[0], force=True).quotes == first
    assert first[0].source_time == source
    assert (market.calls, backup.calls, directed.calls) == (1, 0, 0)


def test_fixed_lunch_snapshot_reuses_the_backup_and_its_route_failure():
    at = [datetime(2026, 11, 10, 12, 0, tzinfo=_SHANGHAI)]
    primary = SequenceMarketClient((RuntimeError("offline"),))
    gateway, _, backup, _ = _gateway(at, at[0].replace(hour=11, minute=30), market=primary)
    first = gateway.fetch_market(observed_at=at[0], force=True)
    assert first.used_fallback and first.failed_sources == {"tencent"}
    assert gateway.fetch_market(observed_at=at[0], force=True) == first
    assert (primary.calls, backup.calls) == (1, 1)


def test_afternoon_open_resumes_physical_collection_and_replaces_lunch_quote():
    at = [datetime(2026, 11, 10, 12, 59, 59, tzinfo=_SHANGHAI)]
    lunch = replace(BuildMarketQuote(), source_time=at[0].replace(hour=11, minute=30, second=0), received_time=at[0])
    reopened_at = at[0].replace(hour=13, minute=0, second=0)
    reopened = replace(lunch, source_time=reopened_at, received_time=reopened_at, price=11.0, high=11.0)
    market = SequenceMarketClient(((lunch,), (reopened,)))
    gateway, _, _, _ = _gateway(at, lunch.source_time, market=market)
    first = gateway.fetch_market(observed_at=at[0], force=True).quotes
    assert first[0].source_time == lunch.source_time
    at[0] = reopened.source_time
    second = gateway.fetch_market(observed_at=at[0], force=True).quotes
    assert market.calls == 2
    assert second[0].source_time == reopened.source_time
    assert second[0].price == 11.0


def test_directed_quotes_alone_cannot_replace_a_full_market_snapshot():
    at = [datetime(2026, 11, 10, 12, 0, tzinfo=_SHANGHAI)]
    source = at[0].replace(hour=11, minute=30)
    gateway, market, _, directed = _gateway(at, source)
    assert tuple(gateway.fetch_candidates(("600001",), observed_at=at[0]))
    assert directed.calls == 1 and market.calls == 0
    assert gateway.fetch_market(observed_at=at[0]).quotes
    assert market.calls == 1


def test_fixed_quote_reuse_keeps_expired_request_restricted_without_new_io():
    at = [datetime(2026, 11, 10, 12, 0, tzinfo=_SHANGHAI)]
    source = at[0].replace(hour=11, minute=30)
    gateway, market, _, directed = _gateway(at, source)
    assert gateway.fetch_market(observed_at=at[0]).quotes
    retained = tuple(gateway.fetch_candidates(("600001",), observed_at=at[0], deadline=at[0]))
    assert retained[0].source_time == source
    assert "market_data_degraded" in retained[0].execution_restrictions
    assert market.calls == 1 and directed.calls == 0


def test_close_boundary_collects_actual_close_instead_of_pinning_last_intraday_quote():
    at = [datetime(2026, 11, 10, 14, 59, 59, tzinfo=_SHANGHAI)]
    intraday = replace(BuildMarketQuote(), source_time=at[0], received_time=at[0])
    closed_at = at[0].replace(hour=15, minute=0, second=0)
    close = replace(intraday, source_time=closed_at, received_time=closed_at, price=11.0, high=11.0)
    market = SequenceMarketClient(((intraday,), (close,)))
    gateway, _, _, _ = _gateway(at, intraday.source_time, market=market)
    assert gateway.fetch_market(observed_at=at[0]).quotes[0].source_time == intraday.source_time
    at[0] = closed_at
    result = gateway.fetch_market(observed_at=at[0]).quotes
    assert market.calls == 2
    assert result[0].source_time == closed_at
    assert gateway.fetch_market(observed_at=at[0]).quotes == result
    assert market.calls == 2


def test_close_retry_replaces_retained_intraday_price_even_when_other_rows_meet_minimum():
    at = [datetime(2026, 11, 10, 14, 59, 59, tzinfo=_SHANGHAI)]
    early = replace(BuildMarketQuote(), source_time=at[0], received_time=at[0])
    close = at[0] + timedelta(seconds=1)
    peer = replace(early, code="600002", source_time=close, received_time=close)
    final = replace(
        early,
        source_time=close + timedelta(seconds=10),
        received_time=close + timedelta(seconds=10),
        price=11.99,
        amount=300_100_000.0,
    )
    confirmed_peer = replace(peer, source_time=final.source_time, received_time=final.received_time)
    market = SequenceMarketClient(((early,), (early, peer), (final, confirmed_peer)))
    gateway, _, _, _ = _gateway(at, early.source_time, market=market)
    assert gateway.fetch_market(observed_at=at[0], force=True).quotes[0].source_time == early.source_time
    at[0] = close
    partial = gateway.fetch_market(observed_at=at[0], force=True).quotes
    assert {row.code: row.source_time for row in partial} == {early.code: early.source_time, peer.code: close}
    at[0] = final.received_time
    recovered = gateway.fetch_market(observed_at=at[0], force=True).quotes
    row = next(row for row in recovered if row.code == final.code)
    assert (row.source_time, row.received_time, row.price, row.amount) == (
        final.source_time, final.received_time, final.price, final.amount,
    )
    assert gateway.fetch_market(observed_at=at[0], force=True).quotes == recovered
    assert market.calls == 3


@pytest.mark.parametrize("second", (0, 1))
def test_forced_close_refresh_rechecks_first_provider_ticks(second):
    close = datetime(2026, 12, 17, 15, tzinfo=_SHANGHAI)
    at = [close + timedelta(seconds=2)]
    first = replace(BuildMarketQuote(), source_time=close.replace(second=second), received_time=at[0])
    final = replace(
        first, price=11.99, amount=300_100_000.0, source_time=close.replace(second=10),
        received_time=close.replace(second=11),
    )
    market = SequenceMarketClient(((first,), (final,)))
    gateway, _, _, _ = _gateway(at, close, market=market)
    assert gateway.fetch_market(observed_at=at[0], force=True).quotes[0].price == first.price
    at[0] = final.received_time
    refreshed = gateway.fetch_market(observed_at=at[0], force=True).quotes
    assert (refreshed[0].price, refreshed[0].amount) == (final.price, final.amount)
    assert gateway.fetch_market(observed_at=at[0], force=True).quotes == refreshed
    assert market.calls == 2


def test_long_never_adopts_a_new_preclose_response_after_close_and_reuses_actual_close():
    at = [datetime(2026, 11, 10, 15, 0, 10, tzinfo=_SHANGHAI)]
    early = at[0].replace(hour=14, minute=59, second=59)
    gateway, _, _, directed = _gateway(at, early)
    codes = ("600001",)
    assert not gateway.fetch_long_quotes(codes, observed_at=at[0], force=True).quotes
    close = at[0].replace(second=0)
    directed.quotes = (replace(directed.quotes[0], source_time=close),)
    actual = gateway.fetch_long_quotes(codes, observed_at=at[0], force=True).quotes
    assert len(actual) == 1 and actual[0].source_time == close
    assert gateway.fetch_long_quotes(codes, observed_at=at[0], force=True).quotes == actual
    assert directed.calls == 2


def test_custom_sessions_reach_collection_merge_filters_and_source_health(application_feature_factory):
    sessions = QuoteSessionTimes(600, 730, 810, 885)
    at = [datetime(2026, 11, 10, 9, 45, tzinfo=_SHANGHAI)]
    source = at[0].replace(hour=12, minute=10)
    gateway, market, _, _ = _gateway(at, source, quote_sessions=sessions)
    assert gateway.fetch_market(observed_at=at[0]).quotes == ()
    assert market.calls == 0
    at[0] = at[0].replace(hour=13, minute=20)
    quotes = gateway.fetch_market(observed_at=at[0], force=True).quotes
    assert len(quotes) == 1 and quotes[0].source_time == source
    feature = replace(application_feature_factory("600001", at[0]), quote=quotes[0])
    policy = replace(HardFilterPolicyFixture(), quote_sessions=sessions)
    rule = next(rule for rule in LevelOneFilterRules(max_age_seconds=30, policy=policy)
                if rule.name == "invalid_quote_time")
    assert rule.predicate(feature, at[0]) is None
    assert DynamicSourceHealth((feature,), at[0], sessions=sessions).healthy_source_count == 1
    assert DynamicSourceHealth((feature,), at[0]).healthy_source_count == 0


def test_nontrading_day_acquires_previous_close_and_reuses_it_without_date_rewrite():
    at = [datetime(2026, 11, 8, 8, 0, tzinfo=_SHANGHAI)]
    close = datetime(2026, 11, 6, 15, 0, tzinfo=_SHANGHAI)
    context = PreviewContext("previous-close", date(2026, 11, 6), at[0])
    gateway, market, _, directed = _gateway(at, close)
    gateway.prepare_preview(context)
    first = gateway.fetch_market(observed_at=at[0], force=True).quotes
    assert first and first[0].source_time == close
    assert gateway.fetch_market(observed_at=at[0]).quotes == first
    assert gateway.fetch_long_quotes(("600001",), observed_at=at[0], preview_context=context).quotes == first
    assert market.calls == 1 and directed.calls == 0
