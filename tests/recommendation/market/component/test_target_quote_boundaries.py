"""Directed quote failure facts survive overlays without crossing Long's boundary."""

from __future__ import annotations

import threading
from collections.abc import Callable, Sequence
from dataclasses import replace
from datetime import datetime, timedelta

import pytest

from tests.helpers.recommendation.market_data import (
    FEATURE_WEIGHT_POLICY,
    LONG_POLICY,
    MARKET_REGIME_POLICY,
    NEWS_POLICY,
    NOW,
    TAIL_POLICY,
    BuildMarketQuote,
    BuildMarketService,
    FeatureBuilder,
    StaticMarketClient,
)
from tests.helpers.recommendation.runtime.long_runtime import BuildLongRuntime
from trader.recommendation.application.ports.long import LongRefreshRequest
from trader.recommendation.application.runtime.schedule import ShanghaiNow
from trader.recommendation.domain.market.models import MarketQuote
from trader.recommendation.domain.publication.models import Strategy
from trader.recommendation.infra.market_data.gateway import MarketDataGateway


class _TargetReplies:
    def __init__(self, replies: Sequence[tuple[MarketQuote, ...] | RuntimeError]) -> None:
        self._replies = iter(replies)
        self.calls = 0

    def fetch_quotes(
        self,
        codes: Sequence[str],
        *,
        timeout_seconds: float | None = None,
        cancel_event: threading.Event | None = None,
    ) -> Sequence[MarketQuote]:
        del codes, timeout_seconds, cancel_event
        self.calls += 1
        reply = next(self._replies)
        if isinstance(reply, RuntimeError):
            raise reply
        return reply


def _gateway(
    quote: MarketQuote,
    target: _TargetReplies,
    wall_clock: Callable[[], datetime],
) -> MarketDataGateway:
    gateway = MarketDataGateway(
        StaticMarketClient((quote,)),
        StaticMarketClient((quote,)),
        target,
        minimum_market_rows=1,
        circuit_breaker_failures=10,
        circuit_breaker_seconds=60,
        wall_clock=wall_clock,
    )
    gateway.fetch_market(observed_at=NOW, force=True)
    return gateway


def test_long_gateway_failure_is_retained_before_expiry_and_recovers_by_code() -> None:
    def quotes(seconds: int) -> tuple[MarketQuote, ...]:
        at = NOW + timedelta(seconds=seconds)
        return tuple(
            replace(BuildMarketQuote(code), source="tencent", source_time=at, received_time=at,
                    data_version=f"target:{seconds}")
            for code in ("600001", "600002", "600003")
        )

    target = _TargetReplies((quotes(0), RuntimeError("offline"), quotes(31)[:1], quotes(32)))
    current = NOW
    gateway = _gateway(quotes(0)[0], target, lambda: current)
    service = BuildMarketService(
        gateway, None,
        FeatureBuilder(NEWS_POLICY, TAIL_POLICY, MARKET_REGIME_POLICY, LONG_POLICY, FEATURE_WEIGHT_POLICY),
        wall_clock=lambda: current,
    )
    runtime, index = BuildLongRuntime(service, completed_at=ShanghaiNow(NOW))
    for seconds, failures, live in ((0, 0, 3), (5, 1, 0), (31, 2, 1), (32, 2, 3)):
        current = ShanghaiNow(NOW) + timedelta(seconds=seconds)
        runtime._execute(LongRefreshRequest(current, "morning_main", force=True))
        projection = index.snapshot(Strategy.LONG).current
        assert projection is not None
        status = runtime.status()
        assert (status.live_count, status.retained_count, status.fetch_failure_count) == (live, 3 - live, failures)
        assert status.last_error_code == {0: "long_quote_unavailable", 1: "long_quotes_partial", 3: ""}[live]
        assert ("long_quote_unavailable" in projection.degraded_reasons) is (live == 0)
        assert ("long_quotes_partial" in projection.degraded_reasons) is (live < 3)
        assert ("long_quotes_stale" in projection.degraded_reasons) is (seconds == 31)
        for position, item in enumerate(projection.items):
            assert item.quote_status == ("live" if position < live else "retained")
            assert item.source_time == (current if position < live else NOW)
        assert all("market_data_degraded" not in q.execution_restrictions for q in gateway.current_quotes(runtime.codes))


@pytest.mark.parametrize("outcome", ("future", "stale", "empty"))
def test_consecutive_target_failure_preserves_each_attempt_diagnosis_when_overlay_cannot_replace(outcome):
    quote = replace(BuildMarketQuote(), source="tencent", data_version="directed:baseline")
    failed_at = NOW + timedelta(seconds=2)
    second_quote = replace(
        quote,
        price=13.0,
        source_time=failed_at + timedelta(seconds=1) if outcome == "future" else NOW - timedelta(seconds=301),
        received_time=failed_at,
        data_version=f"directed:{outcome}",
    )
    target = _TargetReplies(((quote,), RuntimeError("controlled_first_failure"),
                             () if outcome == "empty" else (second_quote,)))
    current_time = [NOW]
    gateway = _gateway(quote, target, lambda: current_time[0])
    baseline = tuple(gateway.fetch_candidates((quote.code,), observed_at=NOW, force=True))
    current_time[0] = NOW + timedelta(seconds=1)
    first = tuple(gateway.fetch_candidates((quote.code,), observed_at=current_time[0], force=True))
    assert "market_data_degraded" in first[0].execution_restrictions
    current_time[0] = failed_at

    repeated = tuple(gateway.fetch_candidates((quote.code,), observed_at=failed_at, force=True))

    assert repeated == first
    assert replace(repeated[0], execution_restrictions=baseline[0].execution_restrictions) == baseline[0]
    snapshot = gateway.canonical_snapshot()
    assert snapshot is not None and snapshot.quotes == repeated
    expected_reason = {
        "future": "tencent:future_observation",
        "stale": f"freshness_expired:{quote.code}:tencent",
        "empty": "tencent:no_data",
    }[outcome]
    assert "tencent:source_failed" in snapshot.degraded_reasons
    assert expected_reason in snapshot.degraded_reasons
    assert snapshot.missing_reasons[f"{quote.code}.price.tencent"] == "targeted_quote_missing"
    assert target.calls == 3


@pytest.mark.parametrize("outcome", ("failure", "empty", "invalid"))
def test_long_failure_preserves_same_code_short_quote_and_later_same_identity_candidate_success(outcome):
    quote = replace(BuildMarketQuote(), source="tencent", data_version="shared:baseline")
    failed_at = NOW + timedelta(seconds=1)
    failure: tuple[MarketQuote, ...] | RuntimeError = {
        "failure": RuntimeError("controlled_long_failure"),
        "empty": (),
        "invalid": (replace(quote, price=None, source_time=failed_at, received_time=failed_at,
                            data_version="long:invalid"),),
    }[outcome]
    target = _TargetReplies(((quote,), failure, (quote,)))
    current_time = [NOW]
    gateway = _gateway(quote, target, lambda: current_time[0])
    baseline = tuple(gateway.fetch_candidates((quote.code,), observed_at=NOW, force=True))
    assert "market_data_degraded" not in baseline[0].execution_restrictions
    current_time[0] = failed_at

    result = gateway.fetch_long_quotes((quote.code,), observed_at=failed_at, force=True)

    assert result.quotes == baseline
    assert result.failed_codes == {quote.code}
    assert tuple(gateway.current_quotes((quote.code,))) == baseline
    snapshot = gateway.canonical_snapshot()
    assert snapshot is not None and snapshot.quotes == baseline
    expected_reason = {
        "failure": "tencent:source_failed",
        "empty": "tencent:no_data",
        "invalid": "tencent:partial_response",
    }[outcome]
    assert expected_reason in snapshot.degraded_reasons
    assert snapshot.missing_reasons[f"{quote.code}.price.tencent"] == "targeted_quote_missing"
    current_time[0] += timedelta(seconds=1)
    following = tuple(gateway.fetch_candidates((quote.code,), observed_at=current_time[0], force=True))
    assert following == baseline
    assert "market_data_degraded" not in following[0].execution_restrictions
    assert tuple(gateway.current_quotes((quote.code,))) == baseline
    assert target.calls == 3


def test_same_identity_target_cannot_clear_failure_restriction_but_new_observation_can():
    quote = replace(BuildMarketQuote(), source="tencent", data_version="guard:baseline")
    recovered_at = NOW + timedelta(seconds=3)
    recovered_quote = replace(
        quote, price=12.02, source_time=recovered_at, received_time=recovered_at, data_version="guard:recovered",
    )
    target = _TargetReplies(((quote,), RuntimeError("controlled_target_failure"), (quote,), (recovered_quote,)))
    current_time = [NOW]
    gateway = _gateway(quote, target, lambda: current_time[0])
    baseline = tuple(gateway.fetch_candidates((quote.code,), observed_at=NOW, force=True))
    current_time[0] += timedelta(seconds=1)
    failed = tuple(gateway.fetch_candidates((quote.code,), observed_at=current_time[0], force=True))
    assert "market_data_degraded" in failed[0].execution_restrictions
    current_time[0] += timedelta(seconds=1)

    same_identity = tuple(gateway.fetch_candidates((quote.code,), observed_at=current_time[0], force=True))

    assert same_identity == failed
    assert replace(same_identity[0], execution_restrictions=baseline[0].execution_restrictions) == baseline[0]
    current_time[0] = recovered_at
    recovered = tuple(gateway.fetch_candidates((quote.code,), observed_at=recovered_at, force=True))
    assert recovered[0].source_time == recovered[0].received_time == recovered_at
    assert recovered[0].price == 12.02
    assert recovered[0].data_version == recovered_quote.data_version
    assert "market_data_degraded" not in recovered[0].execution_restrictions
    assert tuple(gateway.current_quotes((quote.code,))) == recovered
    assert target.calls == 4
