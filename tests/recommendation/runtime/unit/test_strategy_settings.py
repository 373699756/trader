from __future__ import annotations

from dataclasses import replace
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from tests.helpers.recommendation.config_documents import StrategyDocument, WriteStrategyConfig
from tests.helpers.shared.configuration import PROJECT_ROOT
from trader.infra.settings import ConfigurationError
from trader.recommendation.domain.market.feature_schema import FEATURE_SCHEMA_NAMES
from trader.recommendation.domain.market.models import Board
from trader.recommendation.domain.publication.models import Strategy
from trader.recommendation.domain.scoring.scoring import ScoreBoardStrategy
from trader.recommendation.infra.policy_settings import BuildRecommendationPolicy
from trader.recommendation.infra.settings.loading import LoadStrategySettings


@pytest.mark.parametrize("profile", ("v2", "v3"))
def test_scoring_profile_is_an_explicit_versioned_switch(tmp_path, profile: str) -> None:
    raw = StrategyDocument()
    raw["scoring_profile"] = profile
    strategy_path = WriteStrategyConfig(tmp_path, raw)

    settings = LoadStrategySettings(strategy_path)

    assert settings.scoring_profile == profile
    if profile != "v2":
        assert (
            settings.strategy_version
            != LoadStrategySettings(PROJECT_ROOT / "config" / "strategy.json").strategy_version
        )


def test_scoring_profile_override_changes_the_effective_version_without_writing_config() -> None:
    source = PROJECT_ROOT / "config" / "strategy.json"
    original = source.read_bytes()

    default = LoadStrategySettings(source)
    overridden = LoadStrategySettings(source, scoring_profile="v3")

    assert default.scoring_profile == "v2"
    assert overridden.scoring_profile == "v3"
    assert overridden.strategy_version != default.strategy_version
    assert source.read_bytes() == original


def test_unknown_scoring_profile_is_rejected(tmp_path) -> None:
    raw = StrategyDocument()
    raw["scoring_profile"] = "latest"
    strategy_path = WriteStrategyConfig(tmp_path, raw)

    with pytest.raises(ConfigurationError, match="scoring_profile"):
        LoadStrategySettings(strategy_path)


@pytest.mark.parametrize("retired_profile", ("p1", "p2"))
def test_retired_scoring_profile_names_are_rejected(tmp_path, retired_profile: str) -> None:
    raw = StrategyDocument()
    raw["scoring_profile"] = retired_profile
    strategy_path = WriteStrategyConfig(tmp_path, raw)

    with pytest.raises(ConfigurationError, match="scoring_profile"):
        LoadStrategySettings(strategy_path)


def test_retired_tomorrow_specific_profile_key_is_rejected(tmp_path: Path) -> None:
    raw = StrategyDocument()
    raw["tomorrow_scoring_profile"] = raw.pop("scoring_profile")
    strategy_path = WriteStrategyConfig(tmp_path, raw)

    with pytest.raises(ConfigurationError, match="scoring_profile is required"):
        LoadStrategySettings(strategy_path)


def test_feature_schema_contract_can_be_explicitly_reconciled_with_registered_schema(tmp_path) -> None:
    raw = StrategyDocument()
    raw["factor_contract"]["feature_names"] = list(FEATURE_SCHEMA_NAMES)
    raw["factor_contract"]["feature_schema_expected"] = len(FEATURE_SCHEMA_NAMES)
    strategy_path = WriteStrategyConfig(tmp_path, raw)

    strategy = LoadStrategySettings(strategy_path)

    assert "feature_schema" not in strategy.factor_contract
    assert strategy.factor_contract["feature_schema_expected"] == len(FEATURE_SCHEMA_NAMES)


def test_feature_schema_contract_rejects_schema_contract_version_mismatch(tmp_path) -> None:
    raw = StrategyDocument()
    raw["factor_contract"]["feature_schema"] = "feature_schema_unsupported"
    strategy_path = WriteStrategyConfig(tmp_path, raw)

    with pytest.raises(ConfigurationError, match="factor_contract contains unknown keys"):
        LoadStrategySettings(strategy_path)


def test_removed_fusion_weight_is_rejected(tmp_path) -> None:
    raw = StrategyDocument()
    raw["fusion"]["local_weight"] = 0.5
    strategy_path = WriteStrategyConfig(tmp_path, raw)

    with pytest.raises(ConfigurationError, match="strategy.fusion"):
        LoadStrategySettings(strategy_path)


def test_deepseek_weight_cannot_reenter_production_configuration(tmp_path) -> None:
    raw = StrategyDocument()
    raw["fusion"]["deepseek_weight"] = 0.5
    strategy_path = WriteStrategyConfig(tmp_path, raw)

    with pytest.raises(ConfigurationError, match="strategy.fusion"):
        LoadStrategySettings(strategy_path)


def test_non_finite_configuration_number_is_rejected(tmp_path) -> None:
    raw = StrategyDocument()
    raw["selection"]["observation_margin"] = float("nan")
    strategy_path = WriteStrategyConfig(tmp_path, raw)

    with pytest.raises(ConfigurationError, match="finite"):
        LoadStrategySettings(strategy_path)


@pytest.mark.parametrize(
    ("section", "field", "value", "message"),
    (
        ("fusion", "confidence_coverage_min", 0.1, "coverage and known-dimension"),
        ("fusion", "minimum_known_dimensions", 1, "coverage and known-dimension"),
    ),
)
def test_fixed_review_and_observation_gates_cannot_drift(
    tmp_path,
    section: str,
    field: str,
    value: float,
    message: str,
) -> None:
    raw = StrategyDocument()
    raw[section][field] = value
    strategy_path = WriteStrategyConfig(tmp_path, raw)

    with pytest.raises(ConfigurationError, match=message):
        LoadStrategySettings(strategy_path)


def test_adjustable_selection_gate_reaches_policy_and_changes_identity(tmp_path) -> None:
    baseline = LoadStrategySettings(PROJECT_ROOT / "config" / "strategy.json")
    raw = StrategyDocument()
    raw["selection"]["observation_margin"] = 5
    changed = LoadStrategySettings(WriteStrategyConfig(tmp_path, raw))

    assert changed.selection.observation_margin == 5
    assert changed.strategy_version != baseline.strategy_version
    assert BuildRecommendationPolicy(changed).selection.observation_margin == 5


def test_competition_group_limits_reject_fractional_values(tmp_path) -> None:
    raw = StrategyDocument()
    raw["selection"]["competition_group_limits"]["main"] = 2.5

    with pytest.raises(ConfigurationError, match="integers"):
        LoadStrategySettings(WriteStrategyConfig(tmp_path, raw))


@pytest.mark.parametrize("weight_family", ("dimension", "board_local"))
def test_strategy_weight_vectors_are_loaded_from_configuration(tmp_path, weight_family: str) -> None:
    raw = StrategyDocument()
    if weight_family == "dimension":
        weights = raw["dimension_weights"]["tomorrow"]
        first, second = "value_quality", "financial_health"
    else:
        weights = raw["board_local_strategy_weights"]["tomorrow"]["main"]
        first, second = "trend", "stability"
    weights[first] += 0.01
    weights[second] -= 0.01
    strategy_path = WriteStrategyConfig(tmp_path, raw)

    settings = LoadStrategySettings(strategy_path)

    if weight_family == "dimension":
        actual = settings.dimension_weights["tomorrow"]
    else:
        actual = settings.board_local_strategy_weights["tomorrow"]["main"]
    assert actual[first] == pytest.approx(weights[first])
    assert actual[second] == pytest.approx(weights[second])


def test_retired_candidate_configuration_is_absent() -> None:
    raw = StrategyDocument()
    assert "board_candidate_weights" not in raw
    assert "candidate_component_weights" not in raw
    assert not (PROJECT_ROOT / "config" / "candidate.json").exists()


def test_strategy_config_requires_complete_component_weight_families(tmp_path) -> None:
    raw = StrategyDocument()

    assert set(raw["local_component_weights"]) == {"tomorrow", "d25"}
    assert set(raw["local_component_weights"]) == {"tomorrow", "d25"}
    assert set(raw["feature_component_weights"]) == {
        "trend_score",
        "industry_policy_score",
        "risk_protection_score",
    }

    del raw["local_component_weights"]["tomorrow"]["trend"]["breakout_20d"]
    strategy_path = WriteStrategyConfig(tmp_path, raw)

    with pytest.raises(ConfigurationError, match="local_component_weights.tomorrow.trend"):
        LoadStrategySettings(strategy_path)


def test_component_weight_sum_is_rejected(tmp_path) -> None:
    raw = StrategyDocument()
    raw["local_component_weights"]["tomorrow"]["stability"]["low_volatility_score"] = 0.6
    strategy_path = WriteStrategyConfig(tmp_path, raw)

    with pytest.raises(ConfigurationError, match="local_component_weights.tomorrow.stability"):
        LoadStrategySettings(strategy_path)


def test_feature_component_weight_fields_and_sum_are_rejected(tmp_path) -> None:
    raw = StrategyDocument()
    raw["feature_component_weights"]["trend_score"] = {"ma20_60_position": 1.0}
    strategy_path = WriteStrategyConfig(tmp_path, raw)

    with pytest.raises(ConfigurationError, match="feature_component_weights.trend_score"):
        LoadStrategySettings(strategy_path)

    raw["feature_component_weights"]["trend_score"] = {
        "ma20_60_position": 0.7,
        "ma_slope": 0.4,
    }
    strategy_path = WriteStrategyConfig(tmp_path, raw)

    with pytest.raises(ConfigurationError, match="feature_component_weights trend_score weights must sum"):
        LoadStrategySettings(strategy_path)


def test_feature_component_weight_configuration_is_typed_immutable_and_changes_identity(tmp_path) -> None:
    source_path = PROJECT_ROOT / "config" / "strategy.json"
    baseline = LoadStrategySettings(source_path)
    raw = StrategyDocument()
    raw["feature_component_weights"]["trend_score"] = {
        "ma20_60_position": 0.7,
        "ma_slope": 0.3,
    }
    changed_path = WriteStrategyConfig(tmp_path, raw)

    changed = LoadStrategySettings(changed_path)

    assert changed.strategy_version != baseline.strategy_version
    assert changed.feature_component_weights.trend_score == {
        "ma20_60_position": 0.7,
        "ma_slope": 0.3,
    }
    with pytest.raises(TypeError):
        changed.feature_component_weights.trend_score["ma_slope"] = 0.4  # type: ignore[index]


def test_component_weight_configuration_reaches_domain_and_changes_strategy_identity(
    tmp_path,
    application_feature_factory,
) -> None:
    source_path = PROJECT_ROOT / "config" / "strategy.json"
    source = LoadStrategySettings(source_path)
    raw = StrategyDocument()
    weights = raw["local_component_weights"]["tomorrow"]["stability"]
    weights["low_volatility_score"] -= 0.1
    weights["low_drawdown_score"] += 0.1
    changed_path = WriteStrategyConfig(tmp_path, raw)
    changed = LoadStrategySettings(changed_path)
    observed_at = datetime(2026, 9, 10, 10, 0, tzinfo=ZoneInfo("Asia/Shanghai"))
    feature = application_feature_factory("600001", observed_at)
    values = dict(feature.values)
    values["low_volatility_score"] = 80.0
    values["low_drawdown_score"] = 60.0
    feature = replace(feature, quote=replace(feature.quote, board=Board.MAIN), values=values)
    source_policy = BuildRecommendationPolicy(source).board_policy(Strategy.TOMORROW, Board.MAIN)
    changed_policy = BuildRecommendationPolicy(changed).board_policy(Strategy.TOMORROW, Board.MAIN)

    assert source_policy is not None
    assert changed_policy is not None
    assert source.strategy_version != changed.strategy_version
    assert changed_policy.local_component_weights["stability"] == weights
    assert (
        ScoreBoardStrategy(feature, source_policy).components != ScoreBoardStrategy(feature, changed_policy).components
    )


def test_configured_candidate_and_local_weights_preserve_two_strategy_golden_vectors(
    application_feature_factory,
) -> None:
    settings = LoadStrategySettings(PROJECT_ROOT / "config" / "strategy.json")
    policy = BuildRecommendationPolicy(settings)
    observed_at = datetime(2026, 9, 10, 10, 0, tzinfo=ZoneInfo("Asia/Shanghai"))
    source = application_feature_factory("600001", observed_at)
    feature = replace(
        source,
        quote=replace(source.quote, board=Board.MAIN),
        values={
            **source.values,
            "turnover_shock_score": 80.0,
            "amount_shock_score": 60.0,
            "flow_confirmation_score": 70.0,
        },
    )
    expected = {
        Strategy.TOMORROW: (75.58823529411764, 68.20833333333334),
        Strategy.D25: (74.58333333333333, 70.55363321799307),
    }

    for strategy, (_candidate_score, local_score) in expected.items():
        board_policy = policy.board_policy(strategy, Board.MAIN)
        assert board_policy is not None
        assert ScoreBoardStrategy(feature, board_policy).base_score == pytest.approx(local_score)


def test_deepseek_risk_mapping_version_controller_is_rejected(tmp_path) -> None:
    raw = StrategyDocument()
    raw["deepseek_risk_mapping_version"] = "unsupported"
    strategy_path = WriteStrategyConfig(tmp_path, raw)

    with pytest.raises(ConfigurationError, match="strategy contains unknown keys"):
        LoadStrategySettings(strategy_path)


def test_incomplete_risk_trigger_contract_is_rejected(tmp_path) -> None:
    raw = StrategyDocument()
    del raw["risk_rules"][0]["trigger"]
    strategy_path = WriteStrategyConfig(tmp_path, raw)

    with pytest.raises(ConfigurationError, match="missing or unknown fields"):
        LoadStrategySettings(strategy_path)


def test_risk_rule_cannot_use_factor_outside_registered_strategy(tmp_path) -> None:
    raw = StrategyDocument()
    near_limit = next(rule for rule in raw["risk_rules"] if rule["risk_code"] == "near_limit_crowding")
    near_limit["strategies"].append("long")
    strategy_path = WriteStrategyConfig(tmp_path, raw)

    with pytest.raises(ConfigurationError, match="outside its registered strategies"):
        LoadStrategySettings(strategy_path)


def test_risk_identity_fields_reject_non_string_values(tmp_path) -> None:
    raw = StrategyDocument()
    raw["risk_rules"][0]["risk_fact_id_fields"] = ["stock_code", {"invalid": True}]
    strategy_path = WriteStrategyConfig(tmp_path, raw)

    with pytest.raises(ConfigurationError, match="stable identity fields"):
        LoadStrategySettings(strategy_path)


def test_news_signal_rejects_overlapping_keyword_sets(tmp_path) -> None:
    raw = StrategyDocument()
    raw["news_signal"]["negative_keywords"].append(raw["news_signal"]["positive_keywords"][0])
    strategy_path = WriteStrategyConfig(tmp_path, raw)

    with pytest.raises(ConfigurationError, match="must not overlap"):
        LoadStrategySettings(strategy_path)


def test_news_signal_changes_strategy_version(tmp_path) -> None:
    source = PROJECT_ROOT / "config" / "strategy.json"
    baseline = LoadStrategySettings(source)
    raw = StrategyDocument()
    raw["news_signal"]["positive_keywords"].append("订单增长")
    changed_path = WriteStrategyConfig(tmp_path, raw)

    changed = LoadStrategySettings(changed_path)

    assert changed.strategy_version != baseline.strategy_version


def test_news_signal_is_required(tmp_path) -> None:
    raw = StrategyDocument()
    del raw["news_signal"]
    changed_path = WriteStrategyConfig(tmp_path, raw)

    with pytest.raises(ConfigurationError, match="features.news_signal is required"):
        LoadStrategySettings(changed_path)


def test_news_signal_window_is_adjustable_and_changes_identity(tmp_path) -> None:
    baseline = LoadStrategySettings(PROJECT_ROOT / "config" / "strategy.json")
    raw = StrategyDocument()
    raw["news_signal"]["lookback_hours"] = 48
    changed_path = WriteStrategyConfig(tmp_path, raw)

    changed = LoadStrategySettings(changed_path)

    assert changed.news_signal.lookback_hours == 48
    assert changed.strategy_version != baseline.strategy_version


def test_tomorrow_tail_signal_is_required(tmp_path) -> None:
    raw = StrategyDocument()
    del raw["tomorrow_tail_signal"]
    changed_path = WriteStrategyConfig(tmp_path, raw)

    with pytest.raises(ConfigurationError, match="scoring.tomorrow_tail_signal is required"):
        LoadStrategySettings(changed_path)


def test_tomorrow_tail_signal_window_is_adjustable(tmp_path) -> None:
    raw = StrategyDocument()
    raw["tomorrow_tail_signal"]["lookback_minutes"] = 20
    changed_path = WriteStrategyConfig(tmp_path, raw)

    assert LoadStrategySettings(changed_path).tomorrow_tail_signal.lookback_minutes == 20


def test_tomorrow_tail_signal_adjustment_reaches_policy_but_factor_version_is_rejected(tmp_path) -> None:
    raw = StrategyDocument()
    raw["tomorrow_tail_signal"]["volume_score_points_per_ratio"] = 49
    changed_path = WriteStrategyConfig(tmp_path, raw)

    assert LoadStrategySettings(changed_path).tomorrow_tail_signal.volume_score_points_per_ratio == 49
    raw["tomorrow_tail_signal"]["volume_score_points_per_ratio"] = 50
    raw["factor_index"]["tail_volume_ratio"]["version"] = "3"
    changed_path = WriteStrategyConfig(tmp_path, raw)

    with pytest.raises(ConfigurationError, match="contains unknown keys: version"):
        LoadStrategySettings(changed_path)


def test_tomorrow_tail_factor_index_cannot_contradict_executable_formula(tmp_path) -> None:
    raw = StrategyDocument()
    raw["factor_index"]["tail_return_30m"]["formula"] = "clamp(50+tail_return_30m_pct*10)"
    changed_path = WriteStrategyConfig(tmp_path, raw)

    with pytest.raises(ConfigurationError, match="tail_return_30m.formula"):
        LoadStrategySettings(changed_path)


def test_d25_market_regime_policy_is_required_and_adjustable(tmp_path) -> None:
    raw = StrategyDocument()
    del raw["market_regime"]["risk_on_breadth_min"]
    changed_path = WriteStrategyConfig(tmp_path, raw)

    with pytest.raises(ConfigurationError, match="risk_on_breadth_min"):
        LoadStrategySettings(changed_path)

    raw = StrategyDocument()
    raw["market_regime"]["risk_on_breadth_min"] = 61
    changed_path = WriteStrategyConfig(tmp_path, raw)

    assert LoadStrategySettings(changed_path).market_regime.risk_on_breadth_min == 61


def test_company_financial_weights_must_sum_to_one(tmp_path) -> None:
    raw = StrategyDocument()
    raw["company_scoring"]["financial_weights"] = [0.5, 0.4, 0.2]
    changed_path = WriteStrategyConfig(tmp_path, raw)

    with pytest.raises(ValueError, match="company_financial_policy_invalid"):
        LoadStrategySettings(changed_path)
