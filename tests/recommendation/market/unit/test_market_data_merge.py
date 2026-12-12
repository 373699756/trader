from __future__ import annotations

from dataclasses import replace

from datetime import timedelta

import pytest


from trader.infra.market_data.observations import SourceObservation

from trader.recommendation.domain.market.models import CanonicalMarketSnapshot

from trader.recommendation.infra.normalization import columnar_merge as columnar_merge_module

from trader.recommendation.infra.normalization.columnar import (
    ColumnarQuoteBatch,
    MarketChanges,
    TargetedMarketChanges,
)

from trader.recommendation.infra.normalization.columnar_merge import (
    CompleteRealtimeNormalization,
    TryMergeCompleteRealtime,
    TryNormalizeCompleteRealtimeRows,
)

from trader.recommendation.infra.normalization.merge import (
    MergeMarketObservations,
    MergeObservationLimits,
    ObservationFromQuote,
    OverlayCanonicalSnapshot,
)

from trader.recommendation.infra.normalization.merge_quote import MergeCode

from trader.recommendation.infra.normalization.quote import BuildMarketQuote, MarketQuoteInput

from tests.helpers.recommendation.market.market_data_merge import (
    NOW,
    BuildMarketObservation,
)


def test_merge_is_deterministic_and_prefers_eastmoney_at_equal_time() -> None:
    eastmoney = BuildMarketObservation("eastmoney", price=10.0)
    sina = BuildMarketObservation("sina", price=10.04)

    first = MergeMarketObservations((sina, eastmoney), observed_at=NOW, merge_epoch="fixture:1")
    second = MergeMarketObservations((eastmoney, sina), observed_at=NOW, merge_epoch="fixture:1")

    assert isinstance(first, CanonicalMarketSnapshot)
    assert first == second
    assert first.quotes[0].price == 10.0
    assert first.field_sources["600001"]["price"] == "eastmoney"
    assert first.quotes[0].cross_source_deviation_pct == 0.4
    assert first == second
    assert first.merge_epoch == "fixture:1"


def test_complete_realtime_columnar_projection_matches_scalar_field_merge(monkeypatch) -> None:
    complete_fields = {
        "name": "测试股份",
        "price": 10.0,
        "previous_close": 9.8,
        "open_price": 9.9,
        "high": 10.1,
        "low": 9.7,
        "pct_change": 2.0,
        "change_5m": 0.2,
        "speed": 0.3,
        "volume_ratio": 1.4,
        "turnover_rate": 2.0,
        "amount": 300_000_000.0,
        "volume": 30_000_000.0,
        "amplitude": 4.0,
        "market_cap": 20_000_000_000.0,
        "industry": "工业",
        "is_st": False,
        "is_suspended": False,
        "is_one_price_limit": False,
        "is_blacklisted": False,
        "has_major_regulatory_risk": False,
    }
    tencent = replace(BuildMarketObservation("tencent_market"), fields=complete_fields)
    sina = replace(
        BuildMarketObservation("sina", price=10.04),
        fields={**complete_fields, "price": 10.04},
    )

    def reject_intermediate_frame(*_args, **_kwargs):
        raise AssertionError("complete merge winner selection must not build an intermediate frame")

    monkeypatch.setattr(columnar_merge_module.pl, "DataFrame", reject_intermediate_frame)

    projection = TryMergeCompleteRealtime((sina, tencent))
    expected_quote, expected_sources, expected_conflicts = MergeCode(
        "600001",
        (sina, tencent),
        targeted=False,
    )

    assert projection is not None
    assert projection.quotes == (expected_quote,)
    assert projection.quotes[0].volume == 30_000_000.0
    assert expected_sources["volume"] == "tencent"
    assert projection.field_sources == {"600001": expected_sources}
    assert projection.source_versions == {"tencent": "tencent_market-source", "sina": "sina-source"}
    assert projection.conflicts == tuple(sorted(expected_conflicts))
    assert TryMergeCompleteRealtime((tencent, replace(sina, fields={"price": 10.04}))) is None
    assert TryMergeCompleteRealtime((replace(tencent, fields={**complete_fields, "price": "10.0"}), sina)) is None
    assert TryMergeCompleteRealtime((tencent, replace(sina, status="failed", error_code="offline"))) is None
    assert TryMergeCompleteRealtime((tencent, replace(sina, security_identity="600002"))) is None


def test_volume_only_change_survives_scalar_merge_and_both_dirty_projections() -> None:
    observation = BuildMarketObservation("tencent_market")
    first = MergeMarketObservations(
        (replace(observation, fields={**observation.fields, "volume": 1_000.0}),),
        observed_at=NOW,
        merge_epoch="first",
    )
    second = MergeMarketObservations(
        (replace(observation, fields={**observation.fields, "volume": 2_000.0}),),
        observed_at=NOW,
        merge_epoch="second",
    )
    assert first.quotes[0].volume == 1_000.0
    assert second.quotes[0].volume == 2_000.0
    previous = ColumnarQuoteBatch.from_snapshot(first, config_version="config")
    current = ColumnarQuoteBatch.from_snapshot(second, config_version="config")
    full = MarketChanges(previous, current)
    targeted = TargetedMarketChanges(first, second, ("600001",))
    for changes in (full, targeted):
        assert changes.dirty_codes == ("600001",)
        assert changes.dirty_field_families == ("quote_liquidity",)
        assert changes.to_public().dirty_codes == ("600001",)


@pytest.mark.parametrize(
    ("before", "after"),
    (
        ((), ("market_data_degraded",)),
        (("market_data_degraded",), ()),
        (("market_data_degraded",), ("history_price_basis_unavailable",)),
        (("market_data_degraded",), ("market_data_degraded",)),
    ),
)
def test_restriction_only_changes_are_risk_changes_in_both_projections(
    before: tuple[str, ...], after: tuple[str, ...],
) -> None:
    snapshot = MergeMarketObservations((BuildMarketObservation("tencent_market"),), observed_at=NOW, merge_epoch="first")
    first = replace(snapshot, quotes=(replace(snapshot.quotes[0], execution_restrictions=before),))
    second = replace(first, merge_epoch="second", quotes=(replace(first.quotes[0], execution_restrictions=after),))
    previous = ColumnarQuoteBatch.from_snapshot(first, config_version="config")
    current = ColumnarQuoteBatch.from_snapshot(second, config_version="config")

    expected_codes = ("600001",) if before != after else ()
    for changes in (MarketChanges(previous, current), TargetedMarketChanges(first, second, ("600001",))):
        assert changes.dirty_codes == expected_codes
        assert changes.updated_codes == expected_codes
        assert changes.risk_changed_codes == expected_codes
        assert changes.dirty_field_families == (("risk",) if expected_codes else ())
        assert changes.overlay_only is False
        assert changes.to_public().updated_codes == expected_codes

    assert TargetedMarketChanges(first, second, ()).dirty_codes == ()


def test_columnar_merge_failure_uses_scalar_projection_and_marks_degraded(monkeypatch) -> None:
    complete_fields = {
        **BuildMarketObservation("tencent_market").fields,
        "change_5m": 0.2,
        "speed": 0.3,
        "volume_ratio": 1.4,
        "volume": 30_000_000.0,
        "turnover_rate": 2.0,
        "amplitude": 4.0,
        "market_cap": 20_000_000_000.0,
        "is_st": False,
        "is_suspended": False,
        "is_one_price_limit": False,
        "is_blacklisted": False,
        "has_major_regulatory_risk": False,
    }
    tencent = replace(BuildMarketObservation("tencent_market"), fields=complete_fields)
    sina = replace(BuildMarketObservation("sina", price=10.04), fields={**complete_fields, "price": 10.04})

    def fail_winner_projection(*_args, **_kwargs):
        raise columnar_merge_module.pl.exceptions.ComputeError("injected columnar merge failure")

    monkeypatch.setattr(columnar_merge_module, "_winner_indexes", fail_winner_projection)

    snapshot = MergeMarketObservations((sina, tencent), observed_at=NOW, merge_epoch="fixture:1")

    assert snapshot.quotes[0].price == 10.0
    assert "columnar_merge_failed" in snapshot.degraded_reasons


def test_columnar_normalization_matches_scalar_quote_observation() -> None:
    row = {
        "code": "600001",
        "name": "测试股份",
        "price": 10.0,
        "previous_close": 9.8,
        "open_price": 9.9,
        "high": 10.1,
        "low": 9.7,
        "pct_change": 2.0,
        "change_5m": 0.2,
        "speed": 0.3,
        "volume_ratio": 1.4,
        "turnover_rate": 2.0,
        "amount": 300_000_000.0,
        "volume": 30_000_000.0,
        "amplitude": 4.0,
        "market_cap": 20_000_000_000.0,
        "industry": "工业",
    }
    scalar_quote = BuildMarketQuote(
        MarketQuoteInput(
            code="600001",
            name="测试股份",
            price=10.04,
            previous_close=9.8,
            open_price=9.9,
            high=10.1,
            low=9.7,
            pct_change=2.0,
            change_5m=0.2,
            speed=0.3,
            volume_ratio=1.4,
            turnover_rate=2.0,
            amount=300_000_000.0,
            volume=30_000_000.0,
            amplitude=4.0,
            market_cap=20_000_000_000.0,
            industry="工业",
            source="sina",
            source_time=NOW,
            received_time=NOW,
            data_version="sina-source",
        )
    )

    columnar = TryNormalizeCompleteRealtimeRows(
        (row,),
        CompleteRealtimeNormalization(
            source="sina",
            observed_at=NOW,
            source_time=NOW,
            received_at=NOW,
            data_version="sina-source",
            price_multiplier=1.004,
        ),
    )

    assert columnar == (ObservationFromQuote(scalar_quote, source="sina", observed_at=NOW),)
    assert (
        TryNormalizeCompleteRealtimeRows(
            ({**row, "price": "10.0"},),
            CompleteRealtimeNormalization(
                source="sina",
                observed_at=NOW,
                source_time=NOW,
                received_at=NOW,
                data_version="sina-source",
                price_multiplier=1.004,
            ),
        )
        is None
    )


def test_same_source_equal_version_uses_payload_hash_as_deterministic_tie_breaker() -> None:
    lower_hash = replace(BuildMarketObservation("eastmoney", price=10.0), payload_hash="a-payload")
    higher_hash = replace(BuildMarketObservation("eastmoney", price=10.1), payload_hash="z-payload")

    first = MergeMarketObservations((lower_hash, higher_hash), observed_at=NOW, merge_epoch="fixture:1")
    second = MergeMarketObservations((higher_hash, lower_hash), observed_at=NOW, merge_epoch="fixture:1")

    assert first == second
    assert first.quotes[0].price == 10.1
    assert first == second


def test_equal_time_cross_source_overlay_is_direction_independent() -> None:
    eastmoney = MergeMarketObservations(
        (BuildMarketObservation("eastmoney", price=10.0),), observed_at=NOW, merge_epoch="fixture:1"
    )
    sina = MergeMarketObservations((BuildMarketObservation("sina", price=10.1),), observed_at=NOW, merge_epoch="fixture:1")

    eastmoney_base = OverlayCanonicalSnapshot(eastmoney, sina, merge_epoch="fixture:overlay")
    sina_base = OverlayCanonicalSnapshot(sina, eastmoney, merge_epoch="fixture:overlay")

    assert eastmoney_base == sina_base
    assert eastmoney_base.quotes[0].source == "eastmoney"
    assert eastmoney_base.quotes[0].price == 10.0


def test_merge_rejects_future_empty_version_and_late_observations() -> None:
    valid = BuildMarketObservation("eastmoney")
    future = BuildMarketObservation("sina", source_time=NOW + timedelta(microseconds=1))
    future_observed_at = BuildMarketObservation("akshare", observed_at=NOW + timedelta(microseconds=1))
    empty_version = BuildMarketObservation("tencent", data_version="")
    late = BuildMarketObservation("sina", status="late")

    snapshot = MergeMarketObservations(
        (future, future_observed_at, empty_version, late, valid), observed_at=NOW, merge_epoch="fixture:1"
    )

    assert snapshot.quotes[0].source == "eastmoney"
    assert set(snapshot.degraded_reasons) == {
        "akshare:future_observation",
        "sina:future_observation",
        "sina:late",
        "tencent:empty_data_version",
    }


def test_missing_price_source_fallback_uses_source_priority_before_cross_vendor_version() -> None:
    eastmoney = replace(
        BuildMarketObservation("eastmoney", data_version="eastmoney-a"),
        fields={"name": "测试股份"},
        payload_hash="eastmoney-name-only",
    )
    sina = replace(
        BuildMarketObservation("sina", data_version="sina-z"),
        fields={"name": "测试股份"},
        payload_hash="sina-name-only",
    )

    snapshot = MergeMarketObservations((sina, eastmoney), observed_at=NOW, merge_epoch="fixture:1")

    assert snapshot.quotes[0].source == "eastmoney"


def test_source_version_uses_observation_time_before_lexical_version_order() -> None:
    older = BuildMarketObservation(
        "eastmoney",
        price=9.0,
        source_time=NOW - timedelta(seconds=1),
        received_at=NOW - timedelta(seconds=1),
        data_version="z-older",
    )
    newer = BuildMarketObservation("eastmoney", price=10.0, data_version="a-newer")

    snapshot = MergeMarketObservations((older, newer), observed_at=NOW, merge_epoch="fixture:1")

    assert snapshot.quotes[0].price == 10.0
    assert snapshot.source_versions["eastmoney"] == "a-newer"


def test_older_overlay_cannot_replace_newer_quote_or_source_version() -> None:
    older_at = NOW - timedelta(seconds=1)
    older = MergeMarketObservations(
        (
            BuildMarketObservation(
                "eastmoney",
                price=9.0,
                observed_at=older_at,
                source_time=older_at,
                received_at=older_at,
                data_version="z-older",
            ),
        ),
        observed_at=older_at,
        merge_epoch="fixture:1",
    )
    older = replace(
        older,
        conflicts=("price_divergence:600001",),
        missing_reasons={"600001.price.sina": "stale_overlay"},
        degraded_reasons=("sina:late",),
    )
    newer = MergeMarketObservations(
        (BuildMarketObservation("eastmoney", price=10.0, data_version="a-newer"),), observed_at=NOW, merge_epoch="fixture:1"
    )

    combined = OverlayCanonicalSnapshot(newer, older, merge_epoch="fixture:overlay")

    assert combined.quotes[0].price == 10.0
    assert combined.source_versions["eastmoney"] == "a-newer"
    assert combined.conflicts == ()
    assert combined.missing_reasons == {}
    assert combined.degraded_reasons == ()


def test_later_overlay_that_does_not_replace_quote_cannot_regress_source_version() -> None:
    current = MergeMarketObservations(
        (BuildMarketObservation("eastmoney", price=10.0, data_version="a-current"),), observed_at=NOW, merge_epoch="fixture:1"
    )
    later_at = NOW + timedelta(seconds=1)
    stale = MergeMarketObservations(
        (
            BuildMarketObservation(
                "eastmoney",
                price=9.0,
                observed_at=later_at,
                source_time=NOW - timedelta(seconds=1),
                received_at=NOW - timedelta(seconds=1),
                data_version="z-stale",
            ),
        ),
        observed_at=later_at,
        merge_epoch="fixture:1",
    )

    combined = OverlayCanonicalSnapshot(current, stale, merge_epoch="fixture:overlay")

    assert combined.quotes[0].price == 10.0
    assert combined.source_versions["eastmoney"] == "a-current"


def test_older_partial_overlay_cannot_regress_same_source_version_when_adding_a_code() -> None:
    current = MergeMarketObservations(
        (BuildMarketObservation("eastmoney", price=10.0, data_version="a-current"),), observed_at=NOW, merge_epoch="fixture:1"
    )
    older_at = NOW - timedelta(seconds=1)
    older_code = replace(
        BuildMarketObservation(
            "eastmoney",
            price=9.0,
            observed_at=older_at,
            source_time=older_at,
            received_at=older_at,
            data_version="z-older",
        ),
        subject_key="600002",
        security_identity="600002",
    )
    partial = MergeMarketObservations((older_code,), observed_at=NOW + timedelta(seconds=1), merge_epoch="fixture:1")

    combined = OverlayCanonicalSnapshot(current, partial, merge_epoch="fixture:overlay")

    assert tuple(quote.code for quote in combined.quotes) == ("600001", "600002")
    assert combined.source_versions["eastmoney"] == "a-current"


def test_invalid_subject_key_does_not_enter_canonical_snapshot_metadata() -> None:
    invalid = replace(BuildMarketObservation("eastmoney"), subject_key="not-a-code")

    snapshot = MergeMarketObservations((invalid,), observed_at=NOW, merge_epoch="fixture:1")

    assert snapshot.quotes == ()
    assert snapshot.source_versions == {}
    assert snapshot.missing_reasons == {}
    assert "invalid_subject_key:not-a-code" in snapshot.degraded_reasons


def test_unverified_price_divergence_above_half_percent_is_observe_only() -> None:
    snapshot = MergeMarketObservations(
        (BuildMarketObservation("eastmoney", price=10.0), BuildMarketObservation("sina", price=10.051)),
        observed_at=NOW,
        merge_epoch="fixture:1",
    )

    quote = snapshot.quotes[0]
    assert quote.cross_source_deviation_pct == 0.51
    assert quote.cross_source_verified is False
    assert "price_divergence:600001" in snapshot.conflicts
    assert "cross_source_deviation" in quote.execution_restrictions


def test_price_divergence_exactly_half_percent_remains_verified() -> None:
    snapshot = MergeMarketObservations(
        (BuildMarketObservation("eastmoney", price=10.0), BuildMarketObservation("sina", price=10.05)),
        observed_at=NOW,
        merge_epoch="fixture:1",
    )

    quote = snapshot.quotes[0]
    assert quote.cross_source_deviation_pct == 0.5
    assert quote.cross_source_verified is True
    assert "price_divergence:600001" not in snapshot.conflicts


def test_targeted_quote_must_agree_with_a_full_market_source_to_verify_divergence() -> None:
    snapshot = MergeMarketObservations(
        (
            BuildMarketObservation("eastmoney", price=10.0),
            BuildMarketObservation("sina", price=10.01),
            BuildMarketObservation("tencent", price=10.2),
        ),
        observed_at=NOW,
        limits=MergeObservationLimits(targeted_codes=("600001",)),
        merge_epoch="fixture:1",
    )

    quote = snapshot.quotes[0]
    assert quote.price == 10.2
    assert quote.cross_source_verified is False
    assert "price_divergence:600001" in snapshot.conflicts
    assert "cross_source_deviation" in quote.execution_restrictions


def test_targeted_quote_updates_price_without_whole_row_overwrite() -> None:
    eastmoney = replace(
        BuildMarketObservation("eastmoney", price=10.0),
        fields={
            **BuildMarketObservation("eastmoney", price=10.0).fields,
            "has_major_regulatory_risk": True,
        },
        payload_hash="eastmoney-full-row",
    )
    tencent = replace(
        BuildMarketObservation("tencent", price=10.02),
        fields={"price": 10.02},
        payload_hash="tencent-price-only",
    )

    snapshot = MergeMarketObservations(
        (eastmoney, tencent),
        observed_at=NOW,
        limits=MergeObservationLimits(targeted_codes=("600001",)),
        merge_epoch="fixture:1",
    )

    quote = snapshot.quotes[0]
    assert quote.source == "tencent"
    assert quote.price == 10.02
    assert quote.name == "测试股份"
    assert quote.previous_close == 9.8
    assert quote.has_major_regulatory_risk is True
    assert snapshot.field_sources["600001"]["price"] == "tencent"
    assert snapshot.field_sources["600001"]["name"] == "eastmoney"
    assert snapshot.field_sources["600001"]["has_major_regulatory_risk"] == "eastmoney"


def test_targeted_quote_just_over_half_percent_cannot_pass_with_a_larger_denominator() -> None:
    snapshot = MergeMarketObservations(
        (
            BuildMarketObservation("eastmoney", price=10.0),
            BuildMarketObservation("sina", price=9.99),
            BuildMarketObservation("tencent", price=10.0501),
        ),
        observed_at=NOW,
        limits=MergeObservationLimits(targeted_codes=("600001",)),
        merge_epoch="fixture:1",
    )

    quote = snapshot.quotes[0]
    assert quote.cross_source_deviation_pct > 0.5
    assert quote.cross_source_verified is False
    assert "price_divergence:600001" in snapshot.conflicts
    assert "cross_source_deviation" in quote.execution_restrictions


def test_all_sources_failed_preserves_last_valid_snapshot() -> None:
    previous = MergeMarketObservations((BuildMarketObservation("eastmoney"),), observed_at=NOW, merge_epoch="fixture:1")
    failed = BuildMarketObservation("eastmoney", status="failed")

    recovered = MergeMarketObservations(
        (failed,), observed_at=NOW + timedelta(seconds=10), previous=previous, merge_epoch="fixture:1"
    )

    assert recovered.quotes == previous.quotes
    assert recovered.merge_epoch == previous.merge_epoch
    assert recovered.observed_at == previous.observed_at
    assert "all_sources_failed:last_valid_snapshot" in recovered.degraded_reasons


def test_merge_rejects_trade_date_and_observation_point_conflicts() -> None:
    conflicting_date = replace(
        BuildMarketObservation("sina"),
        trade_date=NOW.date() - timedelta(days=1),
    )
    conflicting_point = replace(
        BuildMarketObservation("tencent"),
        observation_point=NOW + timedelta(seconds=1),
    )

    snapshot = MergeMarketObservations(
        (BuildMarketObservation("eastmoney"), conflicting_date, conflicting_point), observed_at=NOW, merge_epoch="fixture:1"
    )

    assert snapshot.quotes == ()
    assert "trade_date_conflict:600001" in snapshot.degraded_reasons
    assert "observation_point_conflict:600001" in snapshot.degraded_reasons
    assert snapshot.status == "missing"
    assert "conflicting" in snapshot.failure_categories


@pytest.mark.parametrize("security_identity", ("different-security", "600002"))
def test_merge_rejects_security_identity_and_expired_observations(security_identity: str) -> None:
    identity_conflict = replace(BuildMarketObservation("sina"), security_identity=security_identity)
    expired = BuildMarketObservation(
        "eastmoney",
        source_time=NOW - timedelta(seconds=301),
        received_at=NOW - timedelta(seconds=301),
    )

    identity_snapshot = MergeMarketObservations(
        (identity_conflict,),
        observed_at=NOW,
        limits=MergeObservationLimits(max_age_seconds=300.0),
        merge_epoch="fixture:1",
    )
    expired_snapshot = MergeMarketObservations(
        (expired,), observed_at=NOW, limits=MergeObservationLimits(max_age_seconds=300.0), merge_epoch="fixture:1"
    )

    assert identity_snapshot.quotes == ()
    assert "security_identity_conflict:600001" in identity_snapshot.degraded_reasons
    assert "freshness_expired:600001:eastmoney" in expired_snapshot.degraded_reasons
    assert expired_snapshot.status == "missing"
    assert "stale" in expired_snapshot.failure_categories


def test_snapshot_exposes_source_age_and_operational_failure_metadata() -> None:
    snapshot = MergeMarketObservations(
        (BuildMarketObservation("eastmoney", source_time=NOW - timedelta(seconds=12)),), observed_at=NOW, merge_epoch="fixture:1"
    )

    assert snapshot.source_ages_seconds == {"eastmoney": 12.0}
    assert snapshot.status == "fresh"
    assert snapshot.failure_categories == ()


def test_slow_source_cannot_overwrite_realtime_price_and_can_supply_board_identity() -> None:
    realtime = BuildMarketObservation("eastmoney", price=10.0)
    tushare = SourceObservation(
        source="tushare",
        subject_key="600001",
        observed_at=NOW,
        source_time=NOW,
        received_at=NOW,
        effective_at=NOW - timedelta(days=1),
        data_version="tushare-master-initial",
        fields={
            "price": 99.0,
            "board": "main",
            "exchange": "SSE",
            "listing_date": "2020-01-02",
            "listing_age_sessions": 1000.0,
            "has_price_limit": True,
            "exchange_limit_pct": 10.0,
            "rule_version": "cn-board-rules",
            "rule_effective_date": "2023-08-28",
        },
        missing_reasons={},
        payload_hash="master-payload",
        status="success",
        error_code=None,
    )

    snapshot = MergeMarketObservations((tushare, realtime), observed_at=NOW, merge_epoch="fixture:1")

    quote = snapshot.quotes[0]
    assert quote.price == 10.0
    assert quote.board.value == "main"
    assert quote.board_source == "tushare"
    assert quote.board_reliability == "verified"
    assert quote.strategy_hot_cap_pct == 8.0
    assert quote.execution_restrictions == ()
    assert snapshot.field_sources["600001"]["board_reliability"] == "tushare"
    assert snapshot.field_sources["600001"]["listing_age_sessions"] == "trading_calendar"
    assert snapshot.field_sources["600001"]["exchange_limit_pct"] == "local_rule"
    assert snapshot.field_sources["600001"]["strategy_hot_cap_pct"] == "local_rule"

    fields_without_age = dict(tushare.fields)
    fields_without_age.pop("listing_age_sessions")
    missing_age = MergeMarketObservations(
        (replace(tushare, fields=fields_without_age, payload_hash="master-without-age"), realtime),
        observed_at=NOW,
        merge_epoch="fixture:1",
    )
    assert "missing_listing_age_sessions" in missing_age.quotes[0].execution_restrictions
