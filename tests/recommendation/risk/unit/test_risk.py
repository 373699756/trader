from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timedelta

import pytest

from trader.recommendation.domain.evidence.review import (
    RiskFact,
    RiskRule,
)
from trader.recommendation.domain.publication.models import Strategy
from trader.recommendation.domain.risk.rules import (
    AggregateRiskPenalty,
    DeduplicateRiskFacts,
    DeriveLocalRiskFacts,
    ParseRating,
    Rating,
)


def _rule(
    code: str,
    factor: str,
    operator: str,
    thresholds: tuple[float, ...],
    penalty: float,
    *,
    group: str = "independent",
    mode: str = "additive",
    strategies: tuple[str, ...] = ("tomorrow",),
) -> RiskRule:
    return RiskRule(
        code,
        "medium",
        penalty,
        0.7,
        group,
        strategies=strategies,
        trigger_factor=factor,
        trigger_operator=operator,
        trigger_thresholds=thresholds,
        combination_mode=mode,
        risk_fact_id_fields=("stock_code", "risk_code", "actual", "source", "trade_date"),
    )


def test_local_risk_is_config_driven_auditable_and_stable(application_feature_factory) -> None:
    now = datetime.fromisoformat("2026-07-16T10:00:00+08:00")
    feature = application_feature_factory("600001", now)
    feature = replace(feature, values={**feature.values, "custom_risk": 0.75})
    rule = _rule("configured_risk", "custom_risk", "gte", (0.75,), 5.0)

    first = DeriveLocalRiskFacts(feature, now, {rule.risk_code: rule}, strategy=Strategy.TOMORROW)
    later = now + timedelta(minutes=5)
    refreshed = replace(feature, observed_at=later)
    second = DeriveLocalRiskFacts(refreshed, later, {rule.risk_code: rule}, strategy=Strategy.TOMORROW)

    assert first[0].risk_fact_id == second[0].risk_fact_id
    changed = replace(feature, values={**feature.values, "custom_risk": 0.9})
    changed_facts = DeriveLocalRiskFacts(changed, now, {rule.risk_code: rule}, strategy=Strategy.TOMORROW)
    assert first[0].risk_fact_id != changed_facts[0].risk_fact_id
    assert first[0].actual == 0.75
    assert first[0].threshold == ">= 0.75"
    assert first[0].source == feature.quote.source
    assert first[0].observed_at == feature.observed_at


def test_expired_local_evidence_does_not_trigger(application_feature_factory) -> None:
    now = datetime.fromisoformat("2026-07-16T10:00:00+08:00")
    feature = application_feature_factory("600001", now)
    feature = replace(feature, values={**feature.values, "custom_risk": 1.0})
    rule = replace(_rule("configured_risk", "custom_risk", "gte", (0.5,), 5.0), evidence_ttl_hours=1)

    facts = DeriveLocalRiskFacts(
        feature,
        now + timedelta(hours=1, seconds=1),
        {rule.risk_code: rule},
        strategy=Strategy.TOMORROW,
    )

    assert facts == ()


def test_missing_non_finite_and_wrong_strategy_do_not_trigger(application_feature_factory) -> None:
    now = datetime.fromisoformat("2026-07-16T10:00:00+08:00")
    rule = _rule("configured_risk", "custom_risk", "gte", (0.5,), 5.0)
    base = application_feature_factory("600001", now)
    missing = replace(base, values={**base.values, "custom_risk": None})
    non_finite = replace(base, values={**base.values, "custom_risk": float("nan")})
    present = replace(base, values={**base.values, "custom_risk": 1.0})

    assert DeriveLocalRiskFacts(missing, now, {rule.risk_code: rule}, strategy=Strategy.TOMORROW) == ()
    assert DeriveLocalRiskFacts(non_finite, now, {rule.risk_code: rule}, strategy=Strategy.TOMORROW) == ()
    assert DeriveLocalRiskFacts(present, now, {rule.risk_code: rule}, strategy=Strategy.LONG) == ()


@pytest.mark.parametrize("strategy", (Strategy.TOMORROW, Strategy.D25))
def test_seven_short_risks_are_deduplicated_before_capping(application_feature_factory, strategy: Strategy) -> None:
    penalties = {
        "near_limit_crowding": 5.0,
        "price_volume_divergence": 4.0,
        "high_volatility": 3.0,
        "short_term_overheat": 3.0,
        "intraday_reversal": 4.0,
        "liquidity_contraction": 3.0,
        "trend_breakdown": 3.0,
    }
    rules = {
        code: _rule(code, code, "gte", (0.5,), penalty, strategies=("tomorrow", "d25"))
        for code, penalty in penalties.items()
    }
    now = datetime.fromisoformat("2026-07-16T10:00:00+08:00")
    feature = application_feature_factory("600001", now)
    feature = replace(feature, values={**feature.values, **dict.fromkeys(penalties, 0.5)})
    facts = DeriveLocalRiskFacts(feature, now, rules, strategy=strategy)
    assert {fact.risk_code: fact.penalty for fact in facts} == penalties
    assert len({fact.risk_fact_id for fact in facts}) == 7
    assert DeriveLocalRiskFacts(feature, now, rules, strategy=Strategy.LONG) == ()

    repeated = replace(feature, external_risk_facts=facts)
    deduplicated = DeriveLocalRiskFacts(repeated, now, rules, strategy=strategy)

    assert len(deduplicated) == 7
    assert deduplicated == facts
    assert sum(fact.penalty for fact in deduplicated) == 25.0
    assert AggregateRiskPenalty(deduplicated, cap=25.0) == 25.0
    assert AggregateRiskPenalty(deduplicated, cap=24.0) == 24.0


def test_exclusive_groups_keep_highest_while_additive_rules_stack() -> None:
    now = datetime.fromisoformat("2026-07-16T10:00:00+08:00")
    low = RiskFact("low", "low", "low", 3.0, "fixture", now, group="event")
    high = RiskFact("high", "high", "high", 8.0, "fixture", now, group="event")
    extra = RiskFact("extra", "extra", "low", 20.0, "fixture", now, group="structure")
    rules = {
        "low": _rule("low", "x", "eq", (1.0,), 3.0, group="event", mode="exclusive"),
        "high": _rule("high", "x", "eq", (2.0,), 8.0, group="event", mode="exclusive"),
        "extra": _rule("extra", "x", "eq", (3.0,), 20.0, group="structure", mode="additive"),
    }

    facts = DeduplicateRiskFacts((low, high, extra, high), rules=rules)

    assert {fact.risk_fact_id for fact in facts} == {"high", "extra"}
    assert sum(fact.penalty for fact in facts) == 28.0
    assert AggregateRiskPenalty(facts, cap=25.0) == 25.0


def test_fractional_risk_penalties_preserve_decimal_sum() -> None:
    now = datetime.fromisoformat("2026-07-16T10:00:00+08:00")
    facts = (
        RiskFact("a", "a", "low", 0.1, "fixture", now),
        RiskFact("b", "b", "low", 0.2, "fixture", now),
    )
    assert AggregateRiskPenalty(facts, cap=25.0) == 0.3


def test_parse_rating_supports_aliases_and_fallback() -> None:
    assert ParseRating("bullish") is Rating.BULLISH
    assert ParseRating("看多") is Rating.BULLISH
    assert ParseRating("NEUTRAL") is Rating.NEUTRAL
    assert ParseRating("中性") is Rating.NEUTRAL
    assert ParseRating("") is Rating.NEUTRAL
    assert ParseRating("unknown", fallback=Rating.BEARISH) is Rating.BEARISH
