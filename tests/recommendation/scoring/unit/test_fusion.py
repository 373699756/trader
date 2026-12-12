from __future__ import annotations

from dataclasses import replace

from datetime import timedelta

import pytest

from trader.recommendation.domain.candidate.composition import LocalScoreResult

from trader.recommendation.domain.evidence.review import DeepSeekReview, DimensionAssessment, ReviewOutcome, RiskRule

from trader.recommendation.domain.market.models import Evidence

from trader.recommendation.domain.publication.models import FusionMode

from trader.recommendation.domain.risk.fusion import DIMENSION_NAMES, FusionPolicy

from trader.recommendation.domain.risk.rules import DeepseekRiskRuleCode

from tests.helpers.recommendation.scoring.fusion import (
    DIMENSION_WEIGHTS,
    FUSION_POLICY,
    NOW,
    BuildFusionEvidence,
    FuseFixtureScore,
    BuildFusionReview,
    BuildFusionRiskFact,
)


def test_review_dimensions_do_not_change_local_final_score() -> None:
    review = replace(
        BuildFusionReview(50.02),
        dimensions={name: DimensionAssessment(name, 50.02, 0.78125, "positive") for name in DIMENSION_NAMES},
    )
    result = FuseFixtureScore(
        LocalScoreResult(components={"test": 60.5}, base_score=60.5),
        (),
        review,
        dict(zip(DIMENSION_NAMES, (0.1875, 0.25, 0.3125, 0.0, 0.25), strict=True)),
        {},
        FusionMode.HYBRID,
    )
    assert result.score.deepseek_score is None
    assert result.score.final_score == 60.5


def test_fusion_policy_has_no_runtime_weight_defaults() -> None:
    with pytest.raises(TypeError):
        FusionPolicy()  # type: ignore[call-arg]


def test_final_score_keeps_local_risk_once_and_review_only_maps_structured_facts() -> None:
    local_fact = BuildFusionRiskFact("local-risk", "local_rule", 2.0)
    deepseek_fact = BuildFusionRiskFact("deepseek-risk", "regulatory_risk", 0.0, evidence_ids=("e-1",))
    result = FuseFixtureScore(
        LocalScoreResult(components={"test": 82.0}, base_score=82.0),
        (local_fact,),
        BuildFusionReview(100.0, risk_facts=(deepseek_fact,)),
        DIMENSION_WEIGHTS,
        {"regulatory_risk": RiskRule("regulatory_risk", "medium", 3.0, 0.7, "deepseek", 24, False, ("announcement",))},
        FusionMode.HYBRID,
        evidence=(BuildFusionEvidence(),),
        evaluated_at=NOW,
    )

    assert result.score.local_score == 80.0
    assert result.score.deepseek_score is None
    assert result.score.deepseek_risk_penalty == 0.0
    assert result.score.final_score == 80.0
    assert result.deepseek_risk_facts[0].penalty == 0.0


def test_same_risk_fact_is_not_deducted_twice() -> None:
    shared = BuildFusionRiskFact("shared", "regulatory_risk", 2.0, evidence_ids=("e-1",))
    result = FuseFixtureScore(
        LocalScoreResult(components={"test": 82.0}, base_score=82.0),
        (shared,),
        BuildFusionReview(100.0, risk_facts=(shared,)),
        DIMENSION_WEIGHTS,
        {"regulatory_risk": RiskRule("regulatory_risk", "medium", 3.0, 0.7, "shared", 24, False, ("announcement",))},
        FusionMode.HYBRID,
        evidence=(BuildFusionEvidence(),),
        evaluated_at=NOW,
    )

    assert result.score.deepseek_risk_penalty == 0.0
    assert result.score.final_score == 80.0


def test_local_rule_veto_is_preserved_without_model_review() -> None:
    local_fact = BuildFusionRiskFact("local-veto", "regulatory_risk", 15.0, veto=True)

    result = FuseFixtureScore(
        LocalScoreResult(components={"test": 80.0}, base_score=80.0),
        (local_fact,),
        None,
        DIMENSION_WEIGHTS,
        {},
        FusionMode.LOCAL_DEGRADED,
    )

    assert result.veto is True


def test_local_rule_veto_is_preserved_with_model_review() -> None:
    local_fact = BuildFusionRiskFact("local-veto", "regulatory_risk", 15.0, veto=True)

    result = FuseFixtureScore(
        LocalScoreResult(components={"test": 80.0}, base_score=80.0),
        (local_fact,),
        BuildFusionReview(80.0),
        DIMENSION_WEIGHTS,
        {},
        FusionMode.HYBRID,
    )

    assert result.veto is True


def test_local_mode_does_not_apply_a_supplied_model_veto() -> None:
    model_fact = BuildFusionRiskFact("deepseek-risk", "regulatory_risk", 0.0, evidence_ids=("e-1",), veto=True)
    result = FuseFixtureScore(
        LocalScoreResult(components={"test": 80.0}, base_score=80.0),
        (),
        BuildFusionReview(80.0, risk_facts=(model_fact,)),
        DIMENSION_WEIGHTS,
        {"regulatory_risk": RiskRule("regulatory_risk", "high", 15.0, 0.7, "event", 24, True, ("announcement",))},
        FusionMode.LOCAL_DEGRADED,
        evidence=(BuildFusionEvidence(),),
        evaluated_at=NOW,
    )

    assert result.veto is False
    assert result.deepseek_risk_facts == ()


@pytest.mark.parametrize(
    ("raw_code", "severity", "expected_rule"),
    (
        ("regulatory_risk", "low", "regulatory_risk"),
        ("shareholder_reduction", "low", "reduction_or_unlock_low"),
        ("unlock_risk", "high", "reduction_or_unlock_high"),
        ("pledge_risk", "medium", "pledge_risk_medium"),
        ("litigation_risk", "high", "negative_announcement"),
        ("earnings_risk", "low", "negative_announcement"),
    ),
)
def test_v4_risk_facts_are_normalized_to_registered_local_rules(
    raw_code: str,
    severity: str,
    expected_rule: str,
) -> None:
    model_fact = BuildFusionRiskFact(
        "deepseek-risk",
        raw_code,
        0.0,
        severity=severity,
        evidence_ids=("e-1",),
    )
    result = FuseFixtureScore(
        LocalScoreResult(components={"test": 80.0}, base_score=80.0),
        (),
        BuildFusionReview(80.0, risk_facts=(model_fact,)),
        DIMENSION_WEIGHTS,
        {
            expected_rule: RiskRule(
                expected_rule,
                "medium",
                4.0,
                0.7,
                "event",
                24,
                False,
                ("announcement",),
            )
        },
        FusionMode.HYBRID,
        evidence=(BuildFusionEvidence(),),
        evaluated_at=NOW,
    )

    assert tuple(fact.risk_code for fact in result.deepseek_risk_facts) == (expected_rule,)
    assert result.score.deepseek_risk_penalty == 0.0


@pytest.mark.parametrize("severity", ("low", "medium", "high"))
@pytest.mark.parametrize(
    ("raw_code", "expected_template"),
    (
        ("regulatory_risk", "regulatory_risk"),
        ("shareholder_reduction", "reduction_or_unlock_{severity}"),
        ("unlock_risk", "reduction_or_unlock_{severity}"),
        ("pledge_risk", "pledge_risk_{severity}"),
        ("litigation_risk", "negative_announcement"),
        ("earnings_risk", "negative_announcement"),
    ),
)
def test_v4_risk_mapping_is_total_for_every_schema_severity(
    raw_code: str,
    expected_template: str,
    severity: str,
) -> None:
    assert DeepseekRiskRuleCode(raw_code, severity) == expected_template.format(severity=severity)


def test_unregistered_model_risk_code_fails_closed() -> None:
    model_fact = BuildFusionRiskFact("deepseek-risk", "unregistered_model_risk", 0.0, evidence_ids=("e-1",))
    result = FuseFixtureScore(
        LocalScoreResult(components={"test": 80.0}, base_score=80.0),
        (),
        BuildFusionReview(80.0, risk_facts=(model_fact,)),
        DIMENSION_WEIGHTS,
        {
            "unregistered_model_risk": RiskRule(
                "unregistered_model_risk", "medium", 4.0, 0.7, "event", 24, False, ("announcement",)
            )
        },
        FusionMode.HYBRID,
        evidence=(BuildFusionEvidence(),),
        evaluated_at=NOW,
    )

    assert result.deepseek_risk_facts == ()
    assert result.score.deepseek_risk_penalty == 0.0


@pytest.mark.parametrize("mode", [FusionMode.LOCAL_DEGRADED, FusionMode.HYBRID])
def test_missing_or_degraded_review_falls_back_to_local(mode) -> None:
    review = None if mode is FusionMode.HYBRID else BuildFusionReview(100.0)
    result = FuseFixtureScore(
        LocalScoreResult(components={"test": 77.0}, base_score=77.0),
        (),
        review,
        DIMENSION_WEIGHTS,
        {},
        mode,
    )

    assert result.score.final_score == 77.0
    assert result.score.fusion_applied is False
    assert result.score.deepseek_risk_penalty == 0.0


def test_low_confidence_review_is_not_applied() -> None:
    dimensions = {name: DimensionAssessment(name, 100.0, 0.2, "positive") for name in DIMENSION_NAMES}
    review = DeepSeekReview("600001", ReviewOutcome.APPLIED, dimensions, (), NOW)

    result = FuseFixtureScore(
        LocalScoreResult(components={"test": 72.0}, base_score=72.0),
        (),
        review,
        DIMENSION_WEIGHTS,
        {},
        FusionMode.HYBRID,
        FUSION_POLICY,
    )

    assert result.score.confidence_coverage == 0.0
    assert result.score.final_score == 72.0


def test_fusion_uses_the_injected_local_risk_cap() -> None:
    result = FuseFixtureScore(
        LocalScoreResult(components={"test": 72.0}, base_score=72.0),
        (BuildFusionRiskFact("local-risk", "local_rule", 10.0),),
        BuildFusionReview(80.0),
        DIMENSION_WEIGHTS,
        {},
        FusionMode.HYBRID,
        FusionPolicy(5.0),
    )

    assert result.score.final_score == 67.0


def test_fusion_keeps_unrounded_local_precision_until_final_rounding() -> None:
    result = FuseFixtureScore(
        LocalScoreResult(components={"test": 80.005}, base_score=80.005),
        (),
        BuildFusionReview(100.0),
        DIMENSION_WEIGHTS,
        {},
        FusionMode.HYBRID,
    )

    assert result.score.local_score == 80.01
    assert result.score.final_score == 80.01


@pytest.mark.parametrize(
    ("evidence", "expected_veto"),
    [
        (Evidence("e-1", "announcement", "risk", "exchange", NOW - timedelta(hours=1)), True),
        (Evidence("e-1", "news", "risk", "media", NOW - timedelta(hours=1)), False),
        (Evidence("e-1", "announcement", "risk", "exchange", NOW - timedelta(hours=25)), False),
    ],
)
def test_veto_is_mapped_only_by_local_rule_with_valid_fresh_evidence(
    evidence: Evidence,
    expected_veto: bool,
) -> None:
    model_fact = BuildFusionRiskFact("deepseek-risk", "regulatory_risk", 0.0, evidence_ids=("e-1",), veto=True)
    result = FuseFixtureScore(
        LocalScoreResult(components={"test": 80.0}, base_score=80.0),
        (),
        BuildFusionReview(80.0, risk_facts=(model_fact,)),
        DIMENSION_WEIGHTS,
        {"regulatory_risk": RiskRule("regulatory_risk", "high", 15.0, 0.7, "event", 24, True, ("announcement",))},
        FusionMode.HYBRID,
        evidence=(evidence,),
        evaluated_at=NOW,
    )

    assert result.veto is expected_veto
    assert bool(result.deepseek_risk_facts) is expected_veto
