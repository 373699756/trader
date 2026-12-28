from __future__ import annotations

import json
from collections import Counter
from datetime import date, datetime

import pytest

from tests.helpers.recommendation.config_documents import RUNTIME_CONFIG, RuntimeDocument, WriteRuntimeConfig
from tests.helpers.shared.configuration import PROJECT_ROOT
from trader.infra.settings import ConfigurationError, LoadRuntimeSettings
from trader.recommendation.application.runtime.cadence import CadencePlanner
from trader.recommendation.application.runtime.schedule import MarketPhase, PhaseAt
from trader.recommendation.domain.market.quote_freshness import QuoteFreshnessAgeSeconds, QuoteSnapshotTime
from trader.recommendation.infra.policy_settings import BuildCadencePolicy
from trader.recommendation.infra.settings.loading import LoadBlacklistCodes, LoadLongWatchlist, LoadStrategySettings


@pytest.mark.parametrize("attempts", (0, 6, True, 1.5))
def test_configuration_rejects_invalid_full_market_quote_attempts(tmp_path, attempts):
    raw = RuntimeDocument()
    raw["market_data"]["full_market_quote_attempts"] = attempts
    with pytest.raises(ConfigurationError):
        LoadRuntimeSettings(WriteRuntimeConfig(tmp_path, raw))


def test_configuration_contract_is_valid() -> None:
    runtime = LoadRuntimeSettings(RUNTIME_CONFIG)
    strategy = LoadStrategySettings(runtime.strategy_config_path)
    watchlist = LoadLongWatchlist(runtime.long_watchlist_path)

    assert strategy.scoring_profile == "v2"
    assert runtime.config_version.startswith("runtime_sha256_")
    assert strategy.strategy_version.startswith("strategy_sha256_")
    assert runtime.market_data.source_contracts["eastmoney"] == ("eastmoney_quote_security_master")
    assert runtime.api.default_top_n == 12
    assert runtime.api.maximum_top_n == 12
    assert runtime.runtime_dir == PROJECT_ROOT / ".runtime" / "trader"
    assert runtime.data_paths.recommendation("v2") == PROJECT_ROOT / "data/recommendation/v2"
    assert runtime.market_data.eastmoney_timeout_seconds == 8
    assert runtime.market_data.sina_timeout_seconds == 8
    assert runtime.market_data.full_market_primary_timeout_seconds == 12
    assert runtime.market_data.full_market_quote_attempts == 2
    assert runtime.pipeline.executors.source_data.normal_workers == 5
    assert runtime.api.web_snapshot_retention_seconds == 35
    assert runtime.market_data.tushare.timeout_seconds == 8
    assert runtime.market_data.tushare.points == 120
    assert runtime.market_data.source_contracts["tushare"] == "tushare_sdk_120_point_daily_audit"
    assert runtime.market_data.tushare.token_file == PROJECT_ROOT / ".token_key"
    assert set(runtime.market_data.cache_policy.datasets) == {
        "full_market_quotes",
        "model_publication_metadata",
        "candidate_quotes",
        "intraday_minutes",
        "security_master_calendar",
        "canonical_market_snapshot",
        "canonical_candidate_snapshot",
        "current_quote_index",
        "candidate_feature_batch",
        "hard_filter_batch",
        "board_cross_section",
        "market_cross_section",
        "quote_factor_inputs",
        "candidate_preselection",
        "board_score_batch",
        "global_local_draft",
        "competition_group_mapping",
        "raw_deepseek_review",
        "strategy_deepseek_review",
        "deepseek_seen_codes",
        "published_recommendation_view",
        "published_date_index",
    }
    assert runtime.market_data.cache_policy.estimator == "canonical_json_utf8"
    assert runtime.market_data.cache_policy.total_bytes == 512 * 1024 * 1024
    assert runtime.market_data.cache_policy.runtime_reserve_bytes == 8 * 1024 * 1024
    assert runtime.market_data.cache_policy.pool_total_bytes == 520 * 1024 * 1024
    assert runtime.market_data.cache_policy.datasets["candidate_quotes"].capacity == 12000
    assert {name: policy.persisted for name, policy in runtime.market_data.cache_policy.datasets.items()} == {
        "full_market_quotes": False,
        "model_publication_metadata": False,
        "candidate_quotes": False,
        "intraday_minutes": False,
        "security_master_calendar": False,
        "canonical_market_snapshot": False,
        "canonical_candidate_snapshot": False,
        "current_quote_index": False,
        "candidate_feature_batch": False,
        "hard_filter_batch": False,
        "board_cross_section": False,
        "market_cross_section": False,
        "quote_factor_inputs": False,
        "candidate_preselection": False,
        "board_score_batch": False,
        "global_local_draft": False,
        "competition_group_mapping": False,
        "raw_deepseek_review": False,
        "strategy_deepseek_review": False,
        "deepseek_seen_codes": False,
        "published_recommendation_view": False,
        "published_date_index": False,
    }
    assert runtime.performance_budgets.workload.market_rows == 5500
    assert runtime.performance_budgets.workload.candidate_rows == 5500
    assert runtime.performance_budgets.rounds.warmup == 1
    assert runtime.performance_budgets.rounds.measurement == 5
    assert runtime.performance_budgets.latency_p95_ms["market_normalization"] == 250
    assert runtime.performance_budgets.latency_p95_ms["board_preselection"] == 5000
    assert runtime.performance_budgets.latency_p95_ms["market_merge"] == 600
    assert runtime.performance_budgets.latency_p95_ms["canonical_snapshot"] == 900
    assert runtime.performance_budgets.latency_p95_ms["targeted_overlay_commit"] == 100
    assert runtime.performance_budgets.latency_p95_ms["quote_to_draft"] == 5000
    assert runtime.performance_budgets.latency_p95_ms["browser_patch_to_paint"] == 100
    assert runtime.performance_budgets.memory.cache_logical_bytes == 536870912
    assert runtime.performance_budgets.memory.process_peak_rss_bytes == 3221225472
    assert set(runtime.pipeline.cadence_seconds["full_market"].values()) == {10.0}
    assert runtime.pipeline.cadence_seconds["candidate_quotes"]["before_close"] == 10
    assert runtime.pipeline.cadence_seconds["long_quotes"]["before_close"] == 10
    assert runtime.pipeline.cadence_seconds["topk_quotes"]["before_close"] == 10
    assert set(runtime.pipeline.cadence_seconds["score"].values()) == {10.0}
    assert runtime.pipeline.cadence_seconds["score"]["before_close"] == 10
    assert runtime.performance_budgets.data_age_p95_seconds["full_market_main"] == 10
    assert runtime.market_data.circuit_breaker_seconds == 30
    assert runtime.deepseek.daily_hard_limit == 168
    assert runtime.deepseek.strategy_limits == {
        "tomorrow": 38,
        "d25": 16,
        "shared_preheat": 4,
        "emergency": 5,
    }
    assert sum(runtime.deepseek.strategy_limits.values()) == 63
    assert sum(runtime.deepseek.stage_targets.values()) == 31
    assert sum(runtime.deepseek.stage_limits.values()) == 63
    assert sum(limit for stage, limit in runtime.deepseek.stage_limits.items() if stage != "emergency") == 58
    assert runtime.deepseek.timeout_seconds == 20
    assert runtime.deepseek.batch_size == 4
    assert runtime.deepseek.model == "deepseek-v4-flash"
    assert runtime.deepseek.adaptive.cooldown_seconds == 900
    assert runtime.deepseek.adaptive.minimum_application_ratio == pytest.approx(0.4)
    blacklist = LoadBlacklistCodes(runtime.strategy_config_path)
    assert len(blacklist) == 34
    assert blacklist == frozenset(strategy.hard_filters.blacklist_codes)
    assert {"000600", "605117"} <= blacklist
    assert blacklist.isdisjoint({"301611", "600278"})
    assert strategy.hard_filters.structured_risk_thresholds == {
        "major_shareholder_reduction": 0.0,
        "financial_fraud_history": 0.0,
        "official_investigation_history": 0.0,
        "major_illegal_history": 0.0,
        "fund_occupation_history": 0.0,
        "illegal_guarantee_history": 0.0,
        "forced_delisting_risk": 0.0,
        "unlock_risk": 0.0,
        "pledge_risk": 0.0,
        "latest_disclosed_report_loss": 0.0,
        "financial_deterioration": 0.5,
    }
    assert strategy.fusion.local_risk_cap == pytest.approx(25.0)
    regulatory_rule = next(rule for rule in strategy.risk_rules if rule.risk_code == "regulatory_risk")
    assert regulatory_rule.veto is False
    assert regulatory_rule.allowed_evidence_types == ("announcement", "regulatory_filing")
    assert regulatory_rule.trigger_factor == "negative_announcement_level"
    assert regulatory_rule.trigger_thresholds == (3.0,)
    assert regulatory_rule.combination_mode == "exclusive"
    assert strategy.news_signal.lookback_hours == 72.0
    assert strategy.news_signal.freshness_full_score_hours == 1.0
    assert strategy.news_signal.positive_score == 75.0
    assert "回购" in strategy.news_signal.positive_keywords
    assert "减持" in strategy.news_signal.negative_keywords
    assert strategy.tomorrow_tail_signal.lookback_minutes == 30
    assert strategy.tomorrow_tail_signal.minimum_baseline_minutes == 30
    assert strategy.tomorrow_tail_signal.return_score_points_per_pct == 25.0
    assert strategy.tomorrow_tail_signal.volume_score_points_per_ratio == 50.0
    assert strategy.market_regime.risk_on_breadth_min == 60.0
    assert strategy.market_regime.risk_off_breadth_max == 40.0
    assert strategy.selection.review_candidate_limit == 6
    assert strategy.selection.default_top_k == 6
    assert strategy.selection.maximum_top_k == 12
    assert set(strategy.dimension_weights) == {"tomorrow", "d25"}
    assert strategy.long_research.financial_max_age_days == 550
    assert strategy.long_research.pledge_thresholds == (10.0, 20.0, 35.0)
    assert watchlist.watchlist_version.startswith("watchlist_sha256_")
    assert len(watchlist.items) == 113 and len(watchlist.groups) == 33
    categories = {code: group.category for group in watchlist.groups for code in group.codes}
    assert sum(len(group.codes) for group in watchlist.groups) == len(categories) == 113
    assert Counter(categories.values()) == {"chokepoint": 49, "future_growth": 44, "low_price_potential": 20}
    assert "688502" not in categories

    assert {item.code for item in watchlist.items} == categories.keys()
    assert Counter(item.selected_on for item in watchlist.items) == {date(2026, 10, 31): 29, date(2026, 12, 27): 84}
    # A category change must not reset the original date or price.
    anchors = {item.code: (categories[item.code], item.selected_on, item.selection_price) for item in watchlist.items}
    assert anchors["600276"] == ("chokepoint", date(2026, 10, 31), 48.46)
    assert anchors["300308"] == ("future_growth", date(2026, 10, 31), 553.0)
    assert anchors["002962"] == ("chokepoint", date(2026, 12, 27), 10.88)
    document = json.loads(runtime.long_watchlist_path.read_text(encoding="utf-8"))
    assert [(item.code, item.selected_on.isoformat(), item.selection_price) for item in watchlist.items] == [
        (row["code"], row["selected_on"], row["selection_price"]) for row in document["items"]
    ]
    assert all(item.selection_price > 0 for item in watchlist.items)


@pytest.mark.parametrize("controller", ("schema_version", "config_version"))
def test_runtime_rejects_manual_version_controllers(tmp_path, controller: str) -> None:
    raw = RuntimeDocument()
    raw[controller] = "unsupported"
    changed_path = WriteRuntimeConfig(tmp_path, raw)

    with pytest.raises(ConfigurationError, match="runtime contains unknown keys"):
        LoadRuntimeSettings(changed_path)


def test_runtime_schema_rejects_paid_full_market_sources(tmp_path) -> None:
    raw = RuntimeDocument()
    raw["market_data"]["full_market_sources"] = ["eastmoney", "paid_vendor"]
    changed_path = WriteRuntimeConfig(tmp_path, raw)

    with pytest.raises(ConfigurationError, match="unknown keys"):
        LoadRuntimeSettings(changed_path)


def test_runtime_rejects_non_positive_web_snapshot_retention(tmp_path) -> None:
    raw = RuntimeDocument()
    raw["api"]["web_snapshot_retention_seconds"] = 0
    changed_path = WriteRuntimeConfig(tmp_path, raw)

    with pytest.raises(ConfigurationError, match="web_snapshot_retention_seconds"):
        LoadRuntimeSettings(changed_path)


def test_runtime_rejects_removed_freeze_execution_mode(tmp_path) -> None:
    raw = RuntimeDocument()
    raw["pipeline"]["freeze_execution_mode"] = "unsafe_parallel"
    changed_path = WriteRuntimeConfig(tmp_path, raw)

    with pytest.raises(ConfigurationError, match="unknown keys"):
        LoadRuntimeSettings(changed_path)


def test_market_sessions_are_required_and_drive_the_same_business_policy(tmp_path):
    baseline = LoadRuntimeSettings(RUNTIME_CONFIG)
    raw = RuntimeDocument()
    raw["pipeline"]["market_sessions"] = {
        "morning_open": "10:00", "morning_close": "12:10",
        "afternoon_open": "13:30", "afternoon_close": "14:45",
    }
    changed = LoadRuntimeSettings(WriteRuntimeConfig(tmp_path, raw))
    observed = datetime.fromisoformat("2026-11-10T13:20:00+08:00")
    policy = BuildCadencePolicy(changed.pipeline)
    planner = CadencePlanner(policy, started_at=observed)
    assert changed.config_version != baseline.config_version
    assert planner.sessions is policy.sessions
    assert policy.sessions.morning_open == 600 and policy.sessions.afternoon_close == 885
    assert PhaseAt(observed.replace(hour=9), is_trading_day=True, sessions=policy.sessions) is MarketPhase.CLOSED
    source = observed.replace(hour=12, minute=10)
    assert QuoteSnapshotTime(observed, sessions=policy.sessions) == source
    assert QuoteFreshnessAgeSeconds(source, observed, sessions=policy.sessions) == 0
    assert QuoteFreshnessAgeSeconds(source, observed) > 30
    assert not planner.plan(observed.replace(hour=9), is_trading_day=True).tasks
    assert planner.status().sessions == policy.sessions


@pytest.mark.parametrize("field,value", [
    ("morning_open", "9:30"), ("morning_open", True), ("morning_open", "24:00"),
    ("morning_close", "11:30:00"), ("morning_close", "13:00"),
    ("afternoon_open", "11:30"), ("afternoon_close", "15:01"),
])
def test_market_sessions_reject_malformed_overlapping_or_late_times(tmp_path, field, value):
    raw = RuntimeDocument()
    raw["pipeline"]["market_sessions"][field] = value
    with pytest.raises(ConfigurationError):
        LoadRuntimeSettings(WriteRuntimeConfig(tmp_path, raw))


@pytest.mark.parametrize("change", ("missing", "missing_field", "unknown_field"))
def test_market_sessions_do_not_use_implicit_defaults_or_ignore_keys(tmp_path, change):
    raw = RuntimeDocument()
    if change == "missing":
        del raw["pipeline"]["market_sessions"]
    elif change == "missing_field":
        del raw["pipeline"]["market_sessions"]["morning_open"]
    else:
        raw["pipeline"]["market_sessions"]["unknown"] = "09:30"
    with pytest.raises(ConfigurationError):
        LoadRuntimeSettings(WriteRuntimeConfig(tmp_path, raw))


def test_long_quote_maximum_age_loads_explicit_scheduler_value(tmp_path):
    assert LoadRuntimeSettings(RUNTIME_CONFIG).pipeline.long_quote_max_age_seconds == 30.0
    raw = RuntimeDocument()
    raw["pipeline"]["long_quote_max_age_seconds"] = 12.5
    settings = LoadRuntimeSettings(WriteRuntimeConfig(tmp_path, raw))
    assert settings.pipeline.long_quote_max_age_seconds == 12.5


@pytest.mark.parametrize("invalid", (None, True, "30", 0, -1, float("inf"), float("nan")))
def test_long_quote_maximum_age_rejects_invalid_scheduler_value(tmp_path, invalid):
    raw = RuntimeDocument()
    raw["pipeline"]["long_quote_max_age_seconds"] = invalid
    with pytest.raises(ConfigurationError, match="long_quote_max_age_seconds|numbers must be finite"):
        LoadRuntimeSettings(WriteRuntimeConfig(tmp_path, raw))


def test_long_quote_maximum_age_is_required_in_scheduler(tmp_path):
    raw = RuntimeDocument()
    del raw["pipeline"]["long_quote_max_age_seconds"]
    with pytest.raises(ConfigurationError, match="long_quote_max_age_seconds"):
        LoadRuntimeSettings(WriteRuntimeConfig(tmp_path, raw))


def test_company_preload_settings_are_explicit_and_reach_runtime(tmp_path):
    baseline = LoadRuntimeSettings(RUNTIME_CONFIG).pipeline.company_preload
    assert (baseline.timeout_seconds, baseline.publication_attempts) == (30, 3)
    raw = RuntimeDocument()
    raw["pipeline"]["company_preload"] = {"timeout_seconds": 12.5, "publication_attempts": 5}
    tuned = LoadRuntimeSettings(WriteRuntimeConfig(tmp_path, raw)).pipeline.company_preload
    assert (tuned.timeout_seconds, tuned.publication_attempts) == (12.5, 5)


@pytest.mark.parametrize("invalid", (
    None, {}, {"timeout_seconds": 30}, {"timeout_seconds": 0, "publication_attempts": 3},
    {"timeout_seconds": True, "publication_attempts": 3},
    {"timeout_seconds": float("inf"), "publication_attempts": 3},
    {"timeout_seconds": 30, "publication_attempts": False},
    {"timeout_seconds": 30, "publication_attempts": 11},
    {"timeout_seconds": 30, "publication_attempts": 3, "legacy": 1},
))
def test_company_preload_settings_reject_missing_unknown_and_invalid_values(tmp_path, invalid):
    raw = RuntimeDocument()
    if invalid is None:
        del raw["pipeline"]["company_preload"]
    else:
        raw["pipeline"]["company_preload"] = invalid
    with pytest.raises(ConfigurationError):
        LoadRuntimeSettings(WriteRuntimeConfig(tmp_path, raw))


def test_history_preload_settings_change_without_invalidating_feature_identity(tmp_path) -> None:
    baseline = LoadRuntimeSettings(RUNTIME_CONFIG)
    assert baseline.pipeline.history_preload.warn_after_seconds == 300
    raw = RuntimeDocument()
    raw["pipeline"]["history_preload"] = {"warn_after_seconds": 12.5}
    changed = LoadRuntimeSettings(WriteRuntimeConfig(tmp_path, raw))
    assert changed.pipeline.history_preload.warn_after_seconds == 12.5
    assert changed.config_version == baseline.config_version


@pytest.mark.parametrize("preload", [
    {}, {"timeout_seconds": 300}, {"max_attempts": 3},
    {"warn_after_seconds": 300, "max_attempts": 3},
    {"warn_after_seconds": 0},
    {"warn_after_seconds": float("inf")},
    {"warn_after_seconds": float("nan")},
    {"warn_after_seconds": True},
    {"warn_after_seconds": 3601},
])
def test_history_preload_rejects_missing_invalid_and_unknown_parameters(tmp_path, preload) -> None:
    raw = RuntimeDocument()
    raw["pipeline"]["history_preload"] = preload
    with pytest.raises(ConfigurationError):
        LoadRuntimeSettings(WriteRuntimeConfig(tmp_path, raw))


def test_history_preload_section_is_required(tmp_path) -> None:
    raw = RuntimeDocument()
    del raw["pipeline"]["history_preload"]
    with pytest.raises(ConfigurationError, match="history_preload"):
        LoadRuntimeSettings(WriteRuntimeConfig(tmp_path, raw))
