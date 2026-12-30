"""Synthetic registrations preserve identity and count states by trading day."""

from __future__ import annotations

from dataclasses import replace
from datetime import date, timedelta
from typing import Literal

import pytest

from tests.helpers.training.research.registrations import (
    CandidateRegistrationFixture,
    RegistrationPayloadFixture,
    StateRegistrationFixture,
)
from trader.recommendation.domain.scoring.profile_identity import ScoringProfileId
from trader.training.domain.evaluation.research_registration import (
    ResearchModelFamily,
    ResearchNotReadyError,
    ResearchParameter,
    ResearchStateRule,
    ResearchStrategy,
)
from trader.training.domain.evaluation.terminal_holdout import (
    EvaluateTerminalHoldout,
    TerminalHoldoutEvaluation,
    TerminalHoldoutRow,
)
from trader.training.infra.research.registration_codec import DecodeCandidateRegistration, DecodeStateRegistration


@pytest.mark.parametrize("profile_id,family", [
    ("v1", "logistic"), ("v2", "lightgbm"), ("v3", "lambdarank"),
])
@pytest.mark.parametrize("strategy", ["tomorrow", "d25"])
def test_supported_profile_strategy_registrations_round_trip_without_changing_hash(
    profile_id: ScoringProfileId, family: ResearchModelFamily, strategy: ResearchStrategy,
) -> None:
    registration = CandidateRegistrationFixture(profile_id, strategy)
    decoded = DecodeCandidateRegistration(RegistrationPayloadFixture(registration))
    assert decoded == registration
    assert decoded.content_hash == registration.content_hash
    assert decoded.profile_id == profile_id and decoded.strategy == strategy
    assert all(type(parameter.value) is float for parameter in decoded.parameters)
    probability, = decoded.candidate_components
    assert (probability.role, probability.family) == ("target_probability", family)
    assert decoded.control_components == (probability,)


@pytest.mark.parametrize("strategy", ["tomorrow", "d25"])
def test_v5_rejects_missing_or_borrowed_research_components(strategy: ResearchStrategy) -> None:
    with pytest.raises(ResearchNotReadyError, match="research_candidates_unregistered"):
        CandidateRegistrationFixture("v5", strategy)
    payload = RegistrationPayloadFixture(CandidateRegistrationFixture(strategy=strategy))
    payload["profile_id"] = "v5"
    with pytest.raises(ResearchNotReadyError, match="research_candidates_unregistered"):
        DecodeCandidateRegistration(payload)


@pytest.mark.parametrize("side", ["candidate_components", "control_components"])
def test_model_registration_only_accepts_role_family_and_identity_hashes(side: str) -> None:
    payload = RegistrationPayloadFixture(CandidateRegistrationFixture())
    components = payload[side]
    assert isinstance(components, list)
    component, = components
    assert set(component) == {"role", "family", "model_hash", "training_hash", "feature_hash"}
    component["epochs"] = 0
    with pytest.raises(ValueError, match="research_model contains unknown keys"):
        DecodeCandidateRegistration(payload)


@pytest.mark.parametrize("profile_id,family", [("v2", "catboost"), ("v3", "rankglu")])
@pytest.mark.parametrize("strategy", ["tomorrow", "d25"])
def test_single_research_model_preserves_the_registered_production_control(
    profile_id: ScoringProfileId, family: ResearchModelFamily, strategy: ResearchStrategy,
) -> None:
    registration = CandidateRegistrationFixture(profile_id, strategy, fit_dates=750)
    candidate = replace(registration.candidate_components[0], family=family)
    registration = replace(registration, candidate_components=(candidate,))
    assert DecodeCandidateRegistration(RegistrationPayloadFixture(registration)) == registration
    assert registration.control_components[0].family != family


@pytest.mark.parametrize("profile_id,family", [
    ("v1", "lambdarank"), ("v3", "logistic"), ("v2", "rankglu"), ("v3", "catboost"),
])
def test_tomorrow_registration_rejects_a_mismatched_event_model(
    profile_id: ScoringProfileId, family: ResearchModelFamily,
) -> None:
    registration = CandidateRegistrationFixture(profile_id, "tomorrow")
    wrong = replace(registration.candidate_components[0], family=family)
    with pytest.raises(ValueError, match="research_profile_components_mismatch"):
        replace(registration, candidate_components=(wrong,))
    with pytest.raises(ValueError, match="research_profile_components_mismatch"):
        replace(registration, control_components=(wrong,))


@pytest.mark.parametrize("profile_id,family", [("v1", "lambdarank"), ("v3", "logistic")])
def test_probability_comparison_requires_distinct_registered_event_models_with_the_same_features(
    profile_id: ScoringProfileId, family: ResearchModelFamily,
) -> None:
    registration = CandidateRegistrationFixture(profile_id, "d25")
    event, = registration.candidate_components
    control = replace(event, family=family, model_hash="a" * 64)
    with pytest.raises(ValueError, match="research_profile_components_mismatch"):
        replace(registration, control_components=(control,))
    comparison = replace(registration, changed_factor="d25_probability_algorithm", control_components=(control,))
    assert DecodeCandidateRegistration(RegistrationPayloadFixture(comparison)) == comparison
    assert comparison.content_hash != registration.content_hash
    for components in (
        (control, event),
        (replace(control, feature_hash="f" * 64),),
        (replace(control, model_hash=event.model_hash),),
        registration.candidate_components,
    ):
        with pytest.raises(ValueError, match="research_probability_control_mismatch"):
            replace(comparison, control_components=components)


def test_registered_targets_have_a_canonical_strategy_identity() -> None:
    registration = CandidateRegistrationFixture("v3", "tomorrow")
    wrong_target = RegistrationPayloadFixture(registration)
    wrong_target["prediction_target"] = "mean_close_gain_d2_d5_at_least_100_bps"
    with pytest.raises(ValueError, match="research_registration_identity_invalid"):
        DecodeCandidateRegistration(wrong_target)


def test_integer_and_float_candidate_parameters_have_one_canonical_identity() -> None:
    registration = CandidateRegistrationFixture()
    integral = replace(registration, parameters=(ResearchParameter("fit_dates", 750, "trading_days"),))
    floating = replace(registration, parameters=(ResearchParameter("fit_dates", 750.0, "trading_days"),))
    assert integral.content_hash == floating.content_hash
    assert DecodeCandidateRegistration(RegistrationPayloadFixture(integral)).content_hash == integral.content_hash


def test_integer_and_float_daily_state_values_and_thresholds_have_one_canonical_identity() -> None:
    state = StateRegistrationFixture((date(2025, 1, 1), date(2025, 1, 2)))
    integral = replace(
        state, market=replace(state.market, thresholds=(-1, 1)),
        volatility=replace(state.volatility, thresholds=(0,)), liquidity=replace(state.liquidity, thresholds=(1,)),
        days=tuple(replace(day, market_value=1, volatility_value=0, liquidity_value=1) for day in state.days),
    )
    floating = replace(
        state, market=replace(state.market, thresholds=(-1.0, 1.0)),
        volatility=replace(state.volatility, thresholds=(0.0,)), liquidity=replace(state.liquidity, thresholds=(1.0,)),
        days=tuple(replace(day, market_value=1.0, volatility_value=0.0, liquidity_value=1.0) for day in state.days),
    )
    assert integral.content_hash == floating.content_hash
    assert DecodeStateRegistration(RegistrationPayloadFixture(integral)).content_hash == integral.content_hash


@pytest.mark.parametrize(
    "boundary,value,label",
    [
        ("upper_inclusive", -0.500001, "down"), ("upper_inclusive", -0.5, "down"),
        ("upper_inclusive", -0.499999, "sideways"), ("upper_inclusive", 0.5, "sideways"),
        ("upper_inclusive", 0.500001, "up"), ("lower_inclusive", -0.500001, "down"),
        ("lower_inclusive", -0.5, "sideways"), ("lower_inclusive", 0.499999, "sideways"),
        ("lower_inclusive", 0.5, "up"), ("lower_inclusive", 0.500001, "up"),
    ],
)
def test_registered_state_threshold_boundary_is_exact(
    boundary: Literal["upper_inclusive", "lower_inclusive"], value: float, label: str,
) -> None:
    rule = ResearchStateRule("fixture_market", 20, (-0.5, 0.5), ("down", "sideways", "up"), boundary, unit="standardized_ratio")
    assert rule.classify(value) == label


def _state_rows() -> tuple[TerminalHoldoutRow, ...]:
    dates = tuple(date(2024, 1, 1) + timedelta(days=index) for index in range(200))
    registration = StateRegistrationFixture(dates, vary=True)
    result = []
    for day in registration.days:
        market, volatility, liquidity = registration.states(day)
        for code, board in (("600001", "main"), ("300001", "chinext"), ("688001", "star")):
            result.append(TerminalHoldoutRow(
                day.trade_date, code, board, "fixture_industry", market, volatility, liquidity,
                100.0, (102.0,), (0.0,),
                False, False, False, False, -0.1, -0.1, False, False, 10_000, 10_000, True,
                ranking_score=50.0, local_score=50.0, target_probability=0.5,
            ))
    return tuple(result)


def _evaluation(rows: tuple[TerminalHoldoutRow, ...]) -> TerminalHoldoutEvaluation:
    return TerminalHoldoutEvaluation(
        "tomorrow", "score_tomorrow_historical_candidate", "a" * 64, "b" * 64, rows, profile_id="v2",
    )


def test_daily_state_counts_are_invariant_to_row_order_and_stock_multiplicity() -> None:
    rows = _state_rows()
    first = EvaluateTerminalHoldout(_evaluation(rows))
    second = EvaluateTerminalHoldout(_evaluation(tuple(reversed(rows))))
    assert first == second and first.content_hash == second.content_hash
    counts = dict(first.metrics.state_sample_counts)
    assert first.metrics.evaluated_rows == 600 and first.metrics.evaluated_trade_dates == 200
    assert counts["market:up"] == counts["market:down"] == 67
    assert counts["market:sideways"] == 66
    assert counts["volatility:low"] == counts["volatility:high"] == 100
    assert counts["liquidity:low"] == counts["liquidity:high"] == 100
    assert counts["board:main"] == counts["board:chinext"] == counts["board:star"] == 200


def test_mixed_states_for_the_same_trading_day_are_rejected() -> None:
    rows = _state_rows()
    mixed = (rows[0], replace(rows[1], market_state="down"), *rows[2:])
    with pytest.raises(ValueError, match="terminal_daily_state_mixed"):
        EvaluateTerminalHoldout(_evaluation(mixed))
