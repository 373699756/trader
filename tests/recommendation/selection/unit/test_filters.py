from __future__ import annotations

from dataclasses import replace
from datetime import date, timedelta
from zoneinfo import ZoneInfo

import pytest

from tests.helpers.recommendation.configuration import HardFilterPolicyFixture
from trader.recommendation.domain.candidate.filters import (
    ApplyFilters,
    BoardForCode,
    FilterTier,
)
from trader.recommendation.domain.candidate.filters import (
    HardFilter as _HardFilter,
)
from trader.recommendation.domain.candidate.filters import (
    LevelOneFilterRules as _LevelOneFilterRules,
)
from trader.recommendation.domain.candidate.filters import (
    LevelTwoFilterRules as _LevelTwoFilterRules,
)
from trader.recommendation.domain.market.models import Board
from trader.recommendation.domain.market.price_limit import AtUpperLimit


def HardFilter(snapshot, now, *, max_age_seconds, policy=None):
    return _HardFilter(
        snapshot,
        now,
        max_age_seconds=max_age_seconds,
        policy=policy or HardFilterPolicyFixture(),
    )


def LevelOneFilterRules(*, max_age_seconds, policy=None):
    return _LevelOneFilterRules(max_age_seconds=max_age_seconds, policy=policy or HardFilterPolicyFixture())


def LevelTwoFilterRules(*, max_age_seconds, policy=None):
    return _LevelTwoFilterRules(max_age_seconds=max_age_seconds, policy=policy or HardFilterPolicyFixture())


@pytest.mark.parametrize(
    ("code", "expected"),
    [
        ("600001", Board.MAIN),
        ("000001", Board.MAIN),
        ("300001", Board.CHINEXT),
        ("688001", Board.STAR),
        ("830001", Board.UNSUPPORTED),
        ("invalid", Board.UNSUPPORTED),
    ],
)
def test_board_for_code(code, expected) -> None:
    assert BoardForCode(code) is expected


@pytest.mark.parametrize(("base", "price", "rate", "blocked"), [
    (10.05, 11.05, 10, False), (10.05, 11.06, 10, True), (10.05, 11.06, 20, False),
    (10.05, 12.06, 20, True), (0.04, 0.04, 10, False), (0.04, 0.05, 10, True),
])
def test_actual_upper_limit_is_independent_of_vendor_change(feature_factory, observed_at, base, price, rate, blocked):
    snapshot = feature_factory(code="600001")
    quote = replace(
        snapshot.quote, previous_close=base, price=price, exchange_limit_pct=rate, has_price_limit=True,
        pct_change=1, high=price, low=base, open_price=base,
    )
    assert AtUpperLimit(quote) == blocked
    assert not AtUpperLimit(replace(quote, has_price_limit=False))
    result = HardFilter(replace(snapshot, quote=quote), observed_at, max_age_seconds=20)
    assert ("upper_price_limit" in {item.filter_code for item in result.reasons}) == blocked


def test_explicit_board_metadata_cannot_make_an_illegal_code_supported(feature_factory, observed_at) -> None:
    snapshot = feature_factory(code="999999")
    snapshot = replace(snapshot, quote=replace(snapshot.quote, board=Board.MAIN))

    result = HardFilter(snapshot, observed_at, max_age_seconds=20)

    assert result.allowed is False
    assert result.reasons[0].filter_code == "unsupported_code"


@pytest.mark.parametrize(
    ("code", "pct_change", "allowed", "reason"),
    [
        ("600001", 8.00, True, ""),
        ("600001", 8.01, False, "main_board_too_hot"),
        ("300001", 16.00, True, ""),
        ("300001", 16.01, False, "chinext_board_too_hot"),
        ("688001", 16.00, True, ""),
        ("688001", 16.01, False, "star_board_too_hot"),
    ],
)
def test_hot_price_boundaries(feature_factory, observed_at, code, pct_change, allowed, reason) -> None:
    result = HardFilter(feature_factory(code=code, pct_change=pct_change), observed_at, max_age_seconds=20)

    assert result.allowed is allowed
    if reason:
        assert reason in {item.code for item in result.reasons}


def test_filter_reports_source_threshold_and_actual(feature_factory, observed_at) -> None:
    snapshot = feature_factory(values={"amount_median_20d": 49_999_999.0})

    result = HardFilter(snapshot, observed_at, max_age_seconds=20)

    reason = next(item for item in result.reasons if item.code == "insufficient_liquidity")
    assert reason.threshold == ">= 50000000"
    assert reason.actual == 49_999_999.0
    assert reason.source == "fixture"


@pytest.mark.parametrize(
    ("value", "allowed", "reason_code", "actual", "deferred"),
    [
        (None, False, "missing_liquidity_history", None, True),
        (float("nan"), False, "invalid_liquidity_history", "nan", True),
        (float("inf"), False, "invalid_liquidity_history", "inf", True),
        (49_999_999.0, False, "insufficient_liquidity", 49_999_999.0, False),
        (50_000_000.0, True, "", 50_000_000.0, False),
    ],
)
def test_liquidity_history_is_required_with_exact_boundary(
    feature_factory,
    observed_at,
    value,
    allowed,
    reason_code,
    actual,
    deferred,
) -> None:
    result = HardFilter(
        feature_factory(values={"amount_median_20d": value}),
        observed_at,
        max_age_seconds=20,
    )

    assert result.allowed is allowed
    if reason_code:
        audits = result.deferred if deferred else result.reasons
        reason = next(item for item in audits if item.filter_code == reason_code)
        assert reason.threshold == ">= 50000000"
        assert reason.actual == actual
        assert reason.source == "fixture"
        assert reason.observed_at == observed_at


def test_quote_age_boundary_and_future_quote_are_auditable(feature_factory, observed_at) -> None:
    observed_at = observed_at.astimezone(ZoneInfo("Asia/Shanghai")).replace(hour=14, minute=0, second=0, microsecond=0)
    exact = feature_factory()
    exact = replace(exact, quote=replace(exact.quote, source_time=observed_at - timedelta(seconds=20)))
    stale = replace(exact, quote=replace(exact.quote, source_time=observed_at - timedelta(seconds=20.001)))
    future = replace(exact, quote=replace(exact.quote, source_time=observed_at + timedelta(milliseconds=1)))

    assert HardFilter(exact, observed_at, max_age_seconds=20).allowed is True
    assert "stale_quote" in {item.filter_code for item in HardFilter(stale, observed_at, max_age_seconds=20).deferred}
    assert "future_quote" in {item.filter_code for item in HardFilter(future, observed_at, max_age_seconds=20).deferred}


@pytest.mark.parametrize(
    ("field", "value", "expected_code"),
    [
        ("major_shareholder_reduction", 1.0, "major_shareholder_reduction"),
        ("financial_fraud_history", 1.0, "financial_fraud_history"),
        ("official_investigation_history", 1.0, "official_investigation_history"),
        ("major_illegal_history", 1.0, "major_illegal_history"),
        ("fund_occupation_history", 1.0, "fund_occupation_history"),
        ("illegal_guarantee_history", 1.0, "illegal_guarantee_history"),
        ("forced_delisting_risk", 1.0, "forced_delisting_risk"),
        ("pledge_risk", 1.0, "pledge_risk"),
        ("latest_disclosed_report_loss", 1.0, "latest_disclosed_report_loss"),
        ("financial_deterioration", 1.0, "financial_deterioration"),
    ],
)
def test_structured_negative_risks_are_hard_filters(
    feature_factory, observed_at, field: str, value: float, expected_code: str
) -> None:
    snapshot = feature_factory(values={field: value})

    result = HardFilter(snapshot, observed_at, max_age_seconds=20)

    assert result.allowed is False
    assert expected_code in {item.filter_code for item in result.reasons}


def test_missing_structured_risk_is_audited_without_blocking_local_fallback(feature_factory, observed_at) -> None:
    snapshot = feature_factory(values={"corporate_risk_window_unavailable": 1.0})

    result = HardFilter(snapshot, observed_at, max_age_seconds=20)

    assert result.allowed is True
    assert "corporate_risk_window_unavailable" in {item.filter_code for item in result.optional_flags}


def test_structured_risk_audits_keep_first_hit_in_each_policy_group(feature_factory, observed_at) -> None:
    thresholds = {
        "custom_warning": 0.5,
        "financial_fraud_history": 1.0,
        "official_investigation_history": 0.0,
        "fund_occupation_history": 0.0,
    }
    policy = HardFilterPolicyFixture(structured_risk_thresholds=thresholds)
    snapshot = feature_factory(values={field: 2.0 for field in thresholds})
    result = ApplyFilters(snapshot, LevelTwoFilterRules(max_age_seconds=20, policy=policy), now=observed_at)
    assert tuple(reason.code for reason in result.reasons) == ("financial_fraud_history", "custom_warning")


def test_configured_blacklist_is_a_hard_filter(feature_factory, observed_at) -> None:
    snapshot = feature_factory(code="600001")

    result = HardFilter(
        snapshot,
        observed_at,
        max_age_seconds=20,
        policy=HardFilterPolicyFixture(blacklist_codes=frozenset({"600001"})),
    )

    assert result.allowed is False
    assert "blacklisted" in {item.filter_code for item in result.reasons}


def test_filter_index_separates_permanent_issuer_and_dynamic_runtime_rules() -> None:
    level_one = LevelOneFilterRules(max_age_seconds=20)
    level_two = LevelTwoFilterRules(max_age_seconds=20)

    assert {rule.tier for rule in level_one} == {FilterTier.DYNAMIC}
    assert FilterTier.ISSUER_PERMANENT in {rule.tier for rule in level_two}
    assert "st_or_delisting" in {rule.name for rule in level_one}
    assert {rule.name for rule in level_two} >= {
        "blacklisted",
        "permanent_structured_negative_risk",
    }
    assert "dynamic_structured_negative_risk" in {rule.name for rule in level_two}


def test_missing_and_stale_inputs_are_deferred_not_business_rejections(feature_factory, observed_at) -> None:
    observed_at = observed_at.astimezone(ZoneInfo("Asia/Shanghai")).replace(hour=14, minute=0, second=0, microsecond=0)
    stale = replace(
        feature_factory(values={"amount_median_20d": None}),
        quote=replace(feature_factory().quote, source_time=observed_at - timedelta(seconds=21)),
    )

    result = HardFilter(stale, observed_at, max_age_seconds=20)

    assert not result.allowed
    assert {item.code for item in result.deferred} == {"stale_quote", "missing_liquidity_history"}
    assert result.reasons == ()


def test_non_finite_and_structurally_invalid_quotes_are_deferred(feature_factory, observed_at) -> None:
    non_finite = feature_factory(pct_change=float("nan"))
    invalid_ohlc = feature_factory()
    invalid_ohlc = replace(invalid_ohlc, quote=replace(invalid_ohlc.quote, high=11.0, price=12.0))
    invalid_deviation = feature_factory()
    invalid_deviation = replace(
        invalid_deviation,
        quote=replace(invalid_deviation.quote, cross_source_deviation_pct=float("inf")),
    )

    assert "invalid_pct_change" in {
        item.filter_code for item in HardFilter(non_finite, observed_at, max_age_seconds=20).deferred
    }
    assert "invalid_pct_change" not in {
        item.filter_code for item in HardFilter(non_finite, observed_at, max_age_seconds=20).reasons
    }
    assert "invalid_quote_structure" in {
        item.filter_code for item in HardFilter(invalid_ohlc, observed_at, max_age_seconds=20).deferred
    }
    assert "invalid_cross_source_deviation" in {
        item.filter_code for item in HardFilter(invalid_deviation, observed_at, max_age_seconds=20).deferred
    }

    rules = LevelOneFilterRules(max_age_seconds=20)
    for snapshot in (non_finite, invalid_ohlc, invalid_deviation):
        result = ApplyFilters(snapshot, rules, now=observed_at)
        assert result.reasons == ()
        assert result.deferred


@pytest.mark.parametrize(
    ("field", "value", "reason"),
    (
        ("price", None, "invalid_price"),
        ("price", 0.0, "invalid_price"),
        ("price", float("inf"), "invalid_price"),
        ("amount", None, "invalid_amount"),
        ("amount", -1.0, "invalid_amount"),
        ("amount", float("nan"), "invalid_amount"),
        ("high", -1.0, "invalid_quote_structure"),
        ("pct_change", float("nan"), "invalid_pct_change"),
    ),
)
def test_invalid_quote_values_never_become_business_rejections(
    feature_factory, observed_at, field, value, reason
) -> None:
    source = feature_factory()
    invalid = replace(source, quote=replace(source.quote, **{field: value}))

    result = ApplyFilters(invalid, LevelOneFilterRules(max_age_seconds=20), now=observed_at)

    assert not result.allowed
    assert result.reasons == ()
    assert reason in {audit.filter_code for audit in result.deferred}
    assert source.quote.price is not None


@pytest.mark.parametrize(
    ("deviation", "verified", "allowed"),
    [(0.5, False, True), (0.5001, False, True), (0.5001, True, True)],
)
def test_cross_source_deviation_boundary(feature_factory, observed_at, deviation, verified, allowed) -> None:
    snapshot = feature_factory()
    snapshot = replace(
        snapshot,
        quote=replace(
            snapshot.quote,
            cross_source_deviation_pct=deviation,
            cross_source_verified=verified,
        ),
    )

    assert HardFilter(snapshot, observed_at, max_age_seconds=20).allowed is allowed


@pytest.mark.parametrize(("sessions", "allowed"), [(0, False), (1, False), (5, False), (6, True)])
def test_listing_session_boundary_is_enforced(feature_factory, observed_at, sessions, allowed) -> None:
    snapshot = feature_factory(
        board=Board.MAIN,
        board_source="tushare",
        board_reliability="verified",
        listing_date=date(2026, 7, 10),
        listing_age_sessions=sessions,
        has_price_limit=sessions >= 6,
        exchange_limit_pct=10.0 if sessions >= 6 else None,
        rule_version="cn-board-rules",
        rule_effective_date=date(2023, 8, 28),
    )

    result = HardFilter(snapshot, observed_at, max_age_seconds=20)

    assert result.allowed is allowed
    if not allowed:
        assert "new_listing_session" in {reason.filter_code for reason in result.reasons}


def test_board_identity_conflict_and_prefix_fallback_are_observe_only(feature_factory, observed_at) -> None:
    conflict = feature_factory(
        board=Board.MAIN,
        board_source="conflict",
        board_reliability="conflict",
        execution_restrictions=("board_classification_conflict",),
    )
    fallback = feature_factory(
        board=Board.MAIN,
        board_source="code_prefix_fallback",
        board_reliability="degraded",
        execution_restrictions=("board_identity_degraded",),
    )
    missing_age = feature_factory(
        board=Board.MAIN,
        board_source="tushare",
        board_reliability="verified",
        listing_date=date(2020, 1, 2),
        listing_age_sessions=None,
        execution_restrictions=("missing_listing_age_sessions",),
    )

    conflict_result = HardFilter(conflict, observed_at, max_age_seconds=20)
    fallback_result = HardFilter(fallback, observed_at, max_age_seconds=20)
    missing_age_result = HardFilter(missing_age, observed_at, max_age_seconds=20)

    assert conflict_result.allowed is True
    assert fallback_result.allowed is True
    assert missing_age_result.allowed is True
    assert "board_classification_conflict" in {item.filter_code for item in conflict_result.optional_flags}
    assert "board_identity_degraded" in {item.filter_code for item in fallback_result.optional_flags}
    assert "missing_listing_age_sessions" in {item.filter_code for item in missing_age_result.optional_flags}


@pytest.mark.parametrize(
    ("field", "reason"),
    [
        ("is_relisted_first_session", "relisted_first_session"),
        ("is_delisting_period_first_session", "delisting_period_first_session"),
    ],
)
def test_special_first_session_states_are_rejected(feature_factory, observed_at, field, reason) -> None:
    snapshot = feature_factory(**{field: True})

    result = HardFilter(snapshot, observed_at, max_age_seconds=20)

    assert result.allowed is False
    assert reason in {item.filter_code for item in result.reasons}
