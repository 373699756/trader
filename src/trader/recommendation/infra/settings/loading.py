"""Validated configuration loading at the application boundary."""

from __future__ import annotations

import hashlib
import json
import math
import os
from collections.abc import Mapping
from datetime import date, datetime
from pathlib import Path

from trader.infra.settings.parser import (
    Boolean as _boolean,
)
from trader.infra.settings.parser import (
    ConfigurationError,
)
from trader.infra.settings.parser import (
    Integer as _integer,
)
from trader.infra.settings.parser import IntegerMapping as _integer_mapping
from trader.infra.settings.parser import (
    NestedNumberMapping as _nested_number_mapping,
)
from trader.infra.settings.parser import (
    Number as _number,
)
from trader.infra.settings.parser import (
    NumberMapping as _number_mapping,
)
from trader.infra.settings.parser import ReadConfigSections as _read_config_sections
from trader.infra.settings.parser import (
    ReadJsonObject as _read_json_object,
)
from trader.infra.settings.parser import RequireExactKeys as _require_exact_keys
from trader.infra.settings.parser import (
    RequireMapping as _mapping,
)
from trader.infra.settings.parser import (
    Text as _text,
)
from trader.infra.settings.parser import TripleNestedNumberMapping as _triple_nested_number_mapping
from trader.recommendation.domain.market.news import NewsSignalPolicy
from trader.recommendation.domain.market.research import (
    FeatureComponentWeightPolicy,
    LongResearchPolicy,
    MarketRegimePolicy,
)
from trader.recommendation.domain.market.tail import TailSignalPolicy
from trader.recommendation.domain.outcomes.prediction_target import (
    PredictionTarget,
    PredictionTargets,
    ProfilePredictionTargets,
)
from trader.recommendation.domain.publication.long_groups import LongFilingEvidence
from trader.recommendation.domain.publication.models import Strategy
from trader.recommendation.domain.scoring.profile_identity import (
    SCORING_PROFILE_IDS,
    ParseScoringProfile,
    ScoringProfileId,
)
from trader.recommendation.infra.settings.company import ParseCompanyScoringPolicy
from trader.recommendation.infra.settings.factor_validation import ParseFactorDefinition, StrategyContractIdentity
from trader.recommendation.infra.settings.models import (
    FusionSettings,
    HardFilterSettings,
    LongWatchGroup,
    LongWatchGroupSection,
    LongWatchItem,
    LongWatchlist,
    RiskRuleSettings,
    SelectionSettings,
    StrategySettings,
)
from trader.recommendation.infra.settings.strategy_validation import ValidateStrategySettings

_STRATEGY_KEYS = {
    "company_scoring",
    "scoring_profile",
    "fusion",
    "selection",
    "prediction_targets",
    "hard_filters",
    "board_local_strategy_weights",
    "local_component_weights",
    "feature_component_weights",
    "news_signal",
    "tomorrow_tail_signal",
    "market_regime",
    "long_research",
    "dimension_weights",
    "risk_rules",
    "factor_index",
    "factor_contract",
}
_STRATEGY_SECTION_FILES = {
    "selection.json": {"selection", "prediction_targets"},
    "filter.json": {"hard_filters"},
    "scoring.json": {
        "company_scoring",
        "fusion",
        "board_local_strategy_weights",
        "local_component_weights",
        "feature_component_weights",
        "tomorrow_tail_signal",
        "market_regime",
        "dimension_weights",
    },
    "risk.json": {"risk_rules"},
    "long.json": {"long_research"},
}


def LoadBlacklistCodes(strategy_config_path: Path) -> frozenset[str]:
    document = _read_json_object(strategy_config_path.parent / "filter.json")
    _require_exact_keys(document, {"hard_filters"}, "filter")
    return frozenset(_blacklist_codes(_mapping(document, "hard_filters")))


def _blacklist_codes(filters: Mapping[str, object]) -> tuple[str, ...]:
    _require_exact_keys(filters, {"blacklist_codes", "structured_risk_thresholds"}, "strategy.hard_filters")
    codes = filters.get("blacklist_codes")
    if not isinstance(codes, list) or any(
        not isinstance(code, str) or len(code) != 6 or not code.isascii() or not code.isdigit() for code in codes
    ):
        raise ConfigurationError("hard_filters.blacklist_codes must contain six-digit codes")
    if len(codes) != len(set(codes)):
        raise ConfigurationError("hard_filters.blacklist_codes must be unique")
    return tuple(codes)


def LoadStrategySettings(
    config_path: str | os.PathLike[str],
    *,
    scoring_profile: ScoringProfileId | None = None,
) -> StrategySettings:
    return _parse_strategy(_read_strategy(config_path), scoring_profile)


def LoadProfileStrategySettings(
    config_path: str | os.PathLike[str], profiles: tuple[ScoringProfileId, ...],
) -> tuple[StrategySettings, ...]:
    """Derive each selected profile from the same configuration contents."""
    raw = _read_strategy(config_path)
    return tuple(_parse_strategy(raw, profile) for profile in profiles)


def _read_strategy(config_path: str | os.PathLike[str]) -> dict[str, object]:
    path = Path(config_path).expanduser().resolve()
    raw = _read_config_sections(path, {"scoring_profile"}, _STRATEGY_SECTION_FILES, label="strategy")
    feature_sections = _read_json_object(path.parent / "features.json")
    _require_exact_keys(
        feature_sections,
        {"model_contracts", "factor_index", "factor_contract", "news_signal"},
        "features",
    )
    raw.update({key: feature_sections[key] for key in ("factor_index", "factor_contract", "news_signal")})
    _require_exact_keys(raw, _STRATEGY_KEYS, "strategy")
    return raw


def _parse_strategy(raw: dict[str, object], scoring_profile: ScoringProfileId | None) -> StrategySettings:
    configured_profile = _text(raw, "scoring_profile")
    try:
        configured_profile = ParseScoringProfile(configured_profile)
    except ValueError as exc:
        raise ConfigurationError(f"scoring_profile {exc}") from exc
    if scoring_profile is not None:
        try:
            scoring_profile = ParseScoringProfile(scoring_profile)
        except ValueError as exc:
            raise ConfigurationError(f"scoring_profile override {exc}") from exc
        raw = {**raw, "scoring_profile": scoring_profile}
    effective_profile = _text(raw, "scoring_profile")
    fusion_raw = _mapping(raw, "fusion")
    _require_exact_keys(
        fusion_raw,
        {
            "confidence_coverage_min",
            "minimum_known_dimensions",
            "local_risk_cap",
            "score_decimals",
            "rounding",
        },
        "strategy.fusion",
    )
    selection_raw = _mapping(raw, "selection")
    _require_exact_keys(
        selection_raw,
        {
            "default_top_k",
            "maximum_top_k",
            "observation_margin",
            "thresholds",
            "maximum_board_fraction",
            "competition_group_limits",
            "minimum_board_reliability",
            "review_candidate_limit",
        },
        "strategy.selection",
    )
    hard_filters_raw = _mapping(raw, "hard_filters")
    blacklist_codes = _blacklist_codes(hard_filters_raw)
    rules_raw = raw.get("risk_rules")
    if not isinstance(rules_raw, list):
        raise ConfigurationError("risk_rules must be a list")
    risk_rules = tuple(_parse_risk_rule(item, index) for index, item in enumerate(rules_raw))
    dimension_weights = _nested_number_mapping(raw, "dimension_weights")
    board_local_strategy_weights = _triple_nested_number_mapping(raw, "board_local_strategy_weights")
    local_component_weights = _triple_nested_number_mapping(raw, "local_component_weights")
    feature_component_weights_raw = _mapping(raw, "feature_component_weights")
    _require_exact_keys(
        feature_component_weights_raw,
        {"trend_score", "industry_policy_score", "risk_protection_score"},
        "strategy.feature_component_weights",
    )
    try:
        feature_component_weights = FeatureComponentWeightPolicy(
            trend_score=_number_mapping(feature_component_weights_raw, "trend_score"),
            industry_policy_score=_number_mapping(feature_component_weights_raw, "industry_policy_score"),
            risk_protection_score=_number_mapping(feature_component_weights_raw, "risk_protection_score"),
        )
    except ValueError as exc:
        raise ConfigurationError(f"feature_component_weights {exc}") from exc
    news_signal = _parse_news_signal_policy(_mapping(raw, "news_signal"))
    tomorrow_tail_signal = _parse_tail_signal_policy(_mapping(raw, "tomorrow_tail_signal"))
    market_regime = _parse_market_regime_policy(_mapping(raw, "market_regime"))
    long_research = _parse_long_research_policy(_mapping(raw, "long_research"))
    factor_index_raw = _mapping(raw, "factor_index")
    factor_index = {
        str(factor_id): ParseFactorDefinition(str(factor_id), definition)
        for factor_id, definition in factor_index_raw.items()
    }
    settings = StrategySettings(
        strategy_version=StrategyContractIdentity(raw),
        scoring_profile=ParseScoringProfile(effective_profile),
        prediction_targets=_parse_prediction_targets(_mapping(raw, "prediction_targets")),
        fusion=FusionSettings(
            confidence_coverage_min=_number(
                fusion_raw,
                "confidence_coverage_min",
                minimum=0.0,
                maximum=1.0,
            ),
            minimum_known_dimensions=_integer(fusion_raw, "minimum_known_dimensions", minimum=1, maximum=5),
            local_risk_cap=_number(fusion_raw, "local_risk_cap", minimum=0.0, maximum=100.0),
            score_decimals=_integer(fusion_raw, "score_decimals", minimum=0, maximum=6),
            rounding=_text(fusion_raw, "rounding"),
        ),
        selection=SelectionSettings(
            default_top_k=_integer(selection_raw, "default_top_k", minimum=0, maximum=18),
            maximum_top_k=_integer(selection_raw, "maximum_top_k", minimum=0, maximum=18),
            observation_margin=_number(selection_raw, "observation_margin", minimum=0.0),
            thresholds=_number_mapping(selection_raw, "thresholds"),
            maximum_board_fraction=_number(selection_raw, "maximum_board_fraction", minimum=0.01, maximum=1.0),
            competition_group_limits=_integer_mapping(selection_raw, "competition_group_limits", minimum=1),
            minimum_board_reliability=_number(selection_raw, "minimum_board_reliability", minimum=0.0, maximum=1.0),
            review_candidate_limit=_integer(selection_raw, "review_candidate_limit", minimum=1, maximum=120),
        ),
        hard_filters=HardFilterSettings(
            blacklist_codes=blacklist_codes,
            structured_risk_thresholds=_number_mapping(hard_filters_raw, "structured_risk_thresholds"),
        ),
        news_signal=news_signal,
        tomorrow_tail_signal=tomorrow_tail_signal,
        market_regime=market_regime,
        long_research=long_research,
        dimension_weights=dimension_weights,
        board_policy_version="score_first",
        board_local_strategy_weights=board_local_strategy_weights,
        local_component_weights=local_component_weights,
        feature_component_weights=feature_component_weights,
        risk_rules=risk_rules,
        company_scoring=ParseCompanyScoringPolicy(_mapping(raw, "company_scoring")),
        factor_contract=dict(_mapping(raw, "factor_contract")),
        factor_index=factor_index,
    )
    ValidateStrategySettings(settings)
    return settings


def LoadPredictionTargets(strategy_config_path: str | os.PathLike[str]) -> PredictionTargets:
    path = Path(strategy_config_path).expanduser().resolve().parent / "selection.json"
    raw = _read_json_object(path)
    _require_exact_keys(raw, _STRATEGY_SECTION_FILES[path.name], "selection")
    return _parse_prediction_targets(_mapping(raw, "prediction_targets"))


def _parse_prediction_targets(raw: Mapping[str, object]) -> PredictionTargets:
    _require_exact_keys(raw, set(SCORING_PROFILE_IDS), "prediction_targets")
    v1, v2, v3, v5 = (_parse_profile_targets(_mapping(raw, profile), profile) for profile in SCORING_PROFILE_IDS)
    return PredictionTargets(v1, v2, v3, v5)


def _parse_profile_targets(raw: Mapping[str, object], profile: ScoringProfileId) -> ProfilePredictionTargets:
    label = f"prediction_targets.{profile}"
    _require_exact_keys(raw, {"tomorrow_bps", "d25_bps"}, label)
    try:
        tomorrow = _integer(raw, "tomorrow_bps", minimum=0)
        d25 = _integer(raw, "d25_bps", minimum=0)
    except ConfigurationError as exc:
        raise ConfigurationError(f"{label}.{exc}") from exc
    return ProfilePredictionTargets(PredictionTarget(Strategy.TOMORROW, tomorrow), PredictionTarget(Strategy.D25, d25))


def LoadLongWatchlist(config_path: str | os.PathLike[str]) -> LongWatchlist:
    raw = _read_json_object(Path(config_path).expanduser().resolve())
    items_raw = raw.get("items")
    if not isinstance(items_raw, list):
        raise ConfigurationError("long watchlist items must be a list")
    items: list[LongWatchItem] = []
    codes: set[str] = set()
    for index, item in enumerate(items_raw):
        if not isinstance(item, dict):
            raise ConfigurationError(f"long watchlist item {index} must be an object")
        _require_exact_keys(
            item,
            {"code", "name", "industry", "selected_on", "selection_price"} | ({"target_price", "filing"} & item.keys()),
            f"long watchlist item {index}",
        )
        code = _text(item, "code")
        if len(code) != 6 or not code.isdigit() or code in codes:
            raise ConfigurationError(f"invalid or duplicate long watchlist code: {code}")
        codes.add(code)
        target = item.get("target_price")
        if target is not None and (
            not isinstance(target, (int, float))
            or isinstance(target, bool)
            or not math.isfinite(float(target))
            or target <= 0
        ):
            raise ConfigurationError(f"invalid target_price for {code}")
        selected_on = _long_selection_date(item, code)
        selection_price = item.get("selection_price")
        if (
            not isinstance(selection_price, (int, float))
            or isinstance(selection_price, bool)
            or not math.isfinite(float(selection_price))
            or selection_price <= 0
        ):
            raise ConfigurationError(f"invalid selection_price for {code}")
        items.append(
            LongWatchItem(
                code=code,
                name=_text(item, "name"),
                industry=_text(item, "industry"),
                target_price=float(target) if target is not None else None,
                selected_on=selected_on,
                selection_price=float(selection_price),
                filing=_long_filing(_mapping(item, "filing"), code) if "filing" in item else None,
            )
        )
    groups = _parse_long_watch_groups(raw, codes)
    low_price_codes = {code for group in groups if group.category == "low_price_potential" for code in group.codes}
    for member in items:
        if member.filing is not None and member.code not in low_price_codes:
            raise ConfigurationError(f"filing is only allowed for low_price_potential members: {member.code}")
    return LongWatchlist(
        watchlist_version=_configuration_identity("watchlist", raw),
        items=tuple(items),
        groups=groups,
    )


def _long_filing(raw: Mapping[str, object], code: str) -> LongFilingEvidence:
    growth = {
        "quarter_revenue_growth_pct", "quarter_core_growth_pct", "prior_quarter_revenue_growth_pct",
        "prior_quarter_core_growth_pct", "revenue_growth_pct",
    }
    optional = growth | {
        "positive_bases_confirmed", "quarter_parent_profit", "quarter_core_profit", "cash_flow", "debt_ratio_pct",
        "previous_cash_flow", "previous_debt_ratio_pct", "book_value_per_share",
    }
    _require_exact_keys(
        raw, {"report_date", "disclosed_at", "verified_at", "source"} | (optional & raw.keys()), f"filing for {code}",
    )
    confirmed = "positive_bases_confirmed" in raw and _boolean(raw, "positive_bases_confirmed")
    if not confirmed and any(raw.get(key) is not None for key in growth):
        raise ConfigurationError(f"filing growth rates for {code} require positive_bases_confirmed=true")

    def figure(key: str) -> float | None:
        return _number(raw, key) if raw.get(key) is not None else None

    def timestamp(key: str) -> datetime:
        value = _text(raw, key)
        # Python 3.10 accepts the equivalent numeric UTC offset, but not the Z suffix.
        return datetime.fromisoformat(value[:-1] + "+00:00" if value.endswith("Z") else value)

    try:
        report_text = _text(raw, "report_date")
        report_date = date.fromisoformat(report_text)
        if report_date.isoformat() != report_text:
            raise ValueError("report_date must use YYYY-MM-DD")
        return LongFilingEvidence(
            report_date=report_date,
            disclosed_at=timestamp("disclosed_at"),
            verified_at=timestamp("verified_at"),
            source=_text(raw, "source"),
            quarter_parent_profit=figure("quarter_parent_profit"),
            quarter_core_profit=figure("quarter_core_profit"),
            cash_flow=figure("cash_flow"),
            debt_ratio_pct=figure("debt_ratio_pct"),
            previous_cash_flow=figure("previous_cash_flow"),
            previous_debt_ratio_pct=figure("previous_debt_ratio_pct"),
            quarter_revenue_growth_pct=figure("quarter_revenue_growth_pct"),
            quarter_core_growth_pct=figure("quarter_core_growth_pct"),
            prior_quarter_revenue_growth_pct=figure("prior_quarter_revenue_growth_pct"),
            prior_quarter_core_growth_pct=figure("prior_quarter_core_growth_pct"),
            revenue_growth_pct=figure("revenue_growth_pct"),
            book_value_per_share=figure("book_value_per_share"),
            positive_bases_confirmed=confirmed,
        )
    except (ValueError, OverflowError) as exc:
        raise ConfigurationError(f"invalid filing for {code}: {exc}") from exc


def _long_selection_date(item: Mapping[str, object], code: str) -> date:
    selected_on = _text(item, "selected_on")
    try:
        return date.fromisoformat(selected_on)
    except ValueError as exc:
        raise ConfigurationError(f"invalid selected_on for {code}") from exc


def _configuration_identity(label: str, raw: Mapping[str, object]) -> str:
    try:
        payload = json.dumps(raw, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)
    except ValueError as exc:
        raise ConfigurationError(f"{label} configuration numbers must be finite") from exc
    return f"{label}_sha256_{hashlib.sha256(payload.encode('utf-8')).hexdigest()[:20]}"


def _parse_long_watch_groups(raw: Mapping[str, object], item_codes: set[str]) -> tuple[LongWatchGroup, ...]:
    groups_raw = raw.get("groups")
    if groups_raw is None:
        return ()
    if not isinstance(groups_raw, list):
        raise ConfigurationError("long watchlist groups must be a list")
    if not item_codes and not groups_raw:
        return ()
    seen_names: set[tuple[str, str]] = set()
    groups = tuple(
        _parse_long_watch_group(group, index, item_codes, seen_names) for index, group in enumerate(groups_raw)
    )
    low_price_groups = tuple(group for group in groups if group.category == "low_price_potential")
    if len(low_price_groups) < 2:
        raise ConfigurationError("long watchlist must define multiple low_price_potential groups")
    low_price_codes = tuple(code for group in low_price_groups for code in group.codes)
    if len(low_price_codes) > 26:
        raise ConfigurationError("long watchlist low_price_potential groups cannot contain more than 26 codes total")
    if len(set(low_price_codes)) != len(low_price_codes):
        raise ConfigurationError("long watchlist low_price_potential groups cannot contain duplicate codes")
    grouped_codes = tuple(code for group in groups for code in group.codes)
    if len(set(grouped_codes)) != len(grouped_codes):
        raise ConfigurationError("long watchlist codes cannot repeat across groups")
    if set(grouped_codes) != item_codes:
        raise ConfigurationError("every long watchlist item must belong to exactly one group")
    return groups


def _parse_long_watch_group(
    raw: object,
    index: int,
    item_codes: set[str],
    seen_names: set[tuple[str, str]],
) -> LongWatchGroup:
    if not isinstance(raw, dict):
        raise ConfigurationError(f"long watchlist group {index} must be an object")
    name = _text(raw, "name")
    category = _text(raw, "category")
    if category not in {"chokepoint", "future_growth", "low_price_potential"}:
        raise ConfigurationError(f"long watchlist group {name} category is invalid")
    source_section = _text(raw, "source_section") if "source_section" in raw else "current_leaders"
    if source_section not in {"document_scan", "current_leaders"}:
        raise ConfigurationError(f"long watchlist group {name} source_section is invalid")
    key = (category, name)
    if key in seen_names:
        raise ConfigurationError(f"duplicate long watchlist group: {category}/{name}")
    seen_names.add(key)
    codes = _parse_long_group_codes(raw, name, category, item_codes)
    return LongWatchGroup(
        name=name,
        category=category,
        codes=codes,
        source=_text(raw, "source") if "source" in raw else "",
        source_section=source_section,
        sections=_parse_long_group_sections(raw, name, codes),
    )


def _parse_long_group_sections(
    raw: Mapping[str, object],
    name: str,
    group_codes: tuple[str, ...],
) -> tuple[LongWatchGroupSection, ...]:
    sections_raw = raw.get("sections")
    if sections_raw is None:
        source_section = _text(raw, "source_section") if "source_section" in raw else "current_leaders"
        return (LongWatchGroupSection(source_section=source_section, codes=group_codes),)
    if not isinstance(sections_raw, list) or not sections_raw:
        raise ConfigurationError(f"long watchlist group {name} sections must be a non-empty list")
    sections: list[LongWatchGroupSection] = []
    flattened: list[str] = []
    for index, section_raw in enumerate(sections_raw):
        if not isinstance(section_raw, dict):
            raise ConfigurationError(f"long watchlist group {name} section {index} must be an object")
        source_section = _text(section_raw, "source_section")
        if source_section not in {"document_scan", "current_leaders"}:
            raise ConfigurationError(f"long watchlist group {name} source_section is invalid")
        codes_raw = section_raw.get("codes")
        if not isinstance(codes_raw, list) or not codes_raw:
            raise ConfigurationError(f"long watchlist group {name} section {source_section} codes must be non-empty")
        codes = tuple(_parse_section_code(code, name, group_codes) for code in codes_raw)
        flattened.extend(codes)
        sections.append(LongWatchGroupSection(source_section=source_section, codes=codes))
    if tuple(flattened) != group_codes:
        raise ConfigurationError(f"long watchlist group {name} sections must match codes order")
    return tuple(sections)


def _parse_section_code(code: object, group_name: str, group_codes: tuple[str, ...]) -> str:
    if not isinstance(code, str) or code not in group_codes:
        raise ConfigurationError(f"long watchlist group {group_name} section references unknown code: {code}")
    return code


def _parse_long_group_codes(
    raw: Mapping[str, object],
    name: str,
    category: str,
    item_codes: set[str],
) -> tuple[str, ...]:
    codes_raw = raw.get("codes")
    if not isinstance(codes_raw, list) or not codes_raw:
        raise ConfigurationError(f"long watchlist group {name} codes must be a non-empty list")
    maximum = 8 if category == "low_price_potential" else 5
    if len(codes_raw) > maximum:
        raise ConfigurationError(f"long watchlist group {name} cannot contain more than {maximum} codes")
    codes: list[str] = []
    seen_codes: set[str] = set()
    for code in codes_raw:
        _validate_long_group_code(code, name, item_codes, seen_codes)
        assert isinstance(code, str)
        seen_codes.add(code)
        codes.append(code)
    return tuple(codes)


def _validate_long_group_code(
    code: object,
    group_name: str,
    item_codes: set[str],
    seen_codes: set[str],
) -> None:
    if not isinstance(code, str) or len(code) != 6 or not code.isdigit():
        raise ConfigurationError(f"invalid long watchlist group code in {group_name}: {code}")
    if code in seen_codes:
        raise ConfigurationError(f"duplicate long watchlist group code in {group_name}: {code}")
    if code not in item_codes:
        raise ConfigurationError(f"long watchlist group {group_name} references unknown code: {code}")


def _parse_risk_rule(raw: object, index: int) -> RiskRuleSettings:
    if not isinstance(raw, dict):
        raise ConfigurationError(f"risk rule {index} must be an object")
    required_keys = {
        "risk_code",
        "strategies",
        "trigger",
        "severity",
        "penalty",
        "minimum_confidence",
        "evidence_ttl_hours",
        "group",
        "combination_mode",
        "risk_fact_id_fields",
        "veto",
        "allowed_evidence_types",
    }
    optional_keys = {"local_trigger_enabled"}
    if not required_keys.issubset(raw) or set(raw) - required_keys - optional_keys:
        raise ConfigurationError(f"risk rule {index} has missing or unknown fields")
    allowed_evidence_types = raw.get("allowed_evidence_types")
    if not isinstance(allowed_evidence_types, list) or any(
        not isinstance(value, str) or not value for value in allowed_evidence_types
    ):
        raise ConfigurationError(f"risk rule {index} allowed_evidence_types must be a list of non-empty strings")
    strategies = raw.get("strategies")
    if (
        not isinstance(strategies, list)
        or not strategies
        or any(not isinstance(value, str) or value not in {"tomorrow", "d25", "long"} for value in strategies)
        or len(strategies) != len(set(strategies))
    ):
        raise ConfigurationError(f"risk rule {index} strategies must contain supported strategies")
    trigger = _mapping(raw, "trigger")
    _require_exact_keys(trigger, {"factor", "operator", "thresholds"}, f"risk rule {index} trigger")
    operator = _text(trigger, "operator")
    thresholds = trigger.get("thresholds")
    if not isinstance(thresholds, list) or any(
        not isinstance(value, (int, float)) or isinstance(value, bool) or not math.isfinite(float(value))
        for value in thresholds
    ):
        raise ConfigurationError(f"risk rule {index} trigger thresholds must be finite numbers")
    expected_thresholds = {"gte": 1, "eq": 1, "gte_lt": 2}
    if operator not in expected_thresholds or len(thresholds) != expected_thresholds[operator]:
        raise ConfigurationError(f"risk rule {index} trigger operator or threshold count is invalid")
    if operator == "gte_lt" and not float(thresholds[0]) < float(thresholds[1]):
        raise ConfigurationError(f"risk rule {index} trigger range must be increasing")
    combination_mode = _text(raw, "combination_mode")
    if combination_mode not in {"additive", "exclusive"}:
        raise ConfigurationError(f"risk rule {index} combination_mode must be additive or exclusive")
    fact_id_fields = raw.get("risk_fact_id_fields")
    required_id_fields = {"stock_code", "risk_code", "actual", "source", "trade_date"}
    if (
        not isinstance(fact_id_fields, list)
        or any(not isinstance(value, str) or not value for value in fact_id_fields)
        or len(fact_id_fields) != len(set(fact_id_fields))
        or set(fact_id_fields) != required_id_fields
    ):
        raise ConfigurationError(f"risk rule {index} risk_fact_id_fields must define the stable identity fields")
    return RiskRuleSettings(
        risk_code=_text(raw, "risk_code"),
        severity=_text(raw, "severity"),
        penalty=_number(raw, "penalty", minimum=0.0, maximum=30.0),
        minimum_confidence=_number(raw, "minimum_confidence", minimum=0.0, maximum=1.0),
        evidence_ttl_hours=_integer(raw, "evidence_ttl_hours", minimum=1),
        group=_text(raw, "group"),
        veto=_boolean(raw, "veto"),
        allowed_evidence_types=tuple(allowed_evidence_types),
        strategies=tuple(strategies),
        trigger_factor=_text(trigger, "factor"),
        trigger_operator=operator,
        trigger_thresholds=tuple(float(value) for value in thresholds),
        combination_mode=combination_mode,
        risk_fact_id_fields=tuple(str(value) for value in fact_id_fields),
        local_trigger_enabled=(_boolean(raw, "local_trigger_enabled") if "local_trigger_enabled" in raw else True),
    )


def _parse_news_signal_policy(raw: Mapping[str, object]) -> NewsSignalPolicy:
    try:
        return NewsSignalPolicy(
            lookback_hours=_number(raw, "lookback_hours", minimum=0.01),
            freshness_full_score_hours=_number(raw, "freshness_full_score_hours", minimum=0.0),
            positive_score=_number(raw, "positive_score", minimum=0.0, maximum=100.0),
            neutral_score=_number(raw, "neutral_score", minimum=0.0, maximum=100.0),
            negative_score=_number(raw, "negative_score", minimum=0.0, maximum=100.0),
            positive_keywords=_keyword_tuple(raw, "positive_keywords"),
            negative_keywords=_keyword_tuple(raw, "negative_keywords"),
        )
    except ValueError as exc:
        raise ConfigurationError(f"news_signal {exc}") from exc


def _parse_tail_signal_policy(raw: Mapping[str, object]) -> TailSignalPolicy:
    try:
        return TailSignalPolicy(
            lookback_minutes=_integer(raw, "lookback_minutes", minimum=1),
            minimum_baseline_minutes=_integer(raw, "minimum_baseline_minutes", minimum=1),
            return_score_points_per_pct=_number(raw, "return_score_points_per_pct", minimum=0.01),
            volume_score_points_per_ratio=_number(raw, "volume_score_points_per_ratio", minimum=0.01),
        )
    except ValueError as exc:
        raise ConfigurationError(f"tomorrow_tail_signal {exc}") from exc


def _parse_market_regime_policy(raw: Mapping[str, object]) -> MarketRegimePolicy:
    try:
        return MarketRegimePolicy(
            risk_on_breadth_min=_number(raw, "risk_on_breadth_min", minimum=0.0, maximum=100.0),
            risk_off_breadth_max=_number(raw, "risk_off_breadth_max", minimum=0.0, maximum=100.0),
        )
    except ValueError as exc:
        raise ConfigurationError(f"market_regime {exc}") from exc


def _parse_long_research_policy(raw: Mapping[str, object]) -> LongResearchPolicy:
    _require_exact_keys(raw, {"financial", "valuation", "growth", "quality", "financial_deterioration", "pledge_thresholds", "unlock"}, "long_research")
    financial = _mapping(raw, "financial")
    valuation = _mapping(raw, "valuation")
    growth = _mapping(raw, "growth")
    quality = _mapping(raw, "quality")
    deterioration = _mapping(raw, "financial_deterioration")
    unlock = _mapping(raw, "unlock")
    _require_exact_keys(unlock, {"thresholds"}, "long_research.unlock")
    try:
        return LongResearchPolicy(
            financial_max_age_days=_integer(financial, "maximum_age_days", minimum=1),
            pe_full_score_max=_number(valuation, "pe_full_score_max", minimum=0.01),
            pe_zero_score_min=_number(valuation, "pe_zero_score_min", minimum=0.01),
            pb_full_score_max=_number(valuation, "pb_full_score_max", minimum=0.01),
            pb_zero_score_min=_number(valuation, "pb_zero_score_min", minimum=0.01),
            growth_points_per_pct=_number(growth, "score_points_per_pct", minimum=0.01),
            quality_roe_neutral_pct=_number(quality, "roe_neutral_pct"),
            quality_roe_points_per_pct=_number(quality, "roe_score_points_per_pct", minimum=0.01),
            financial_revenue_deterioration_pct=_number(deterioration, "revenue_growth_lte"),
            financial_profit_deterioration_pct=_number(deterioration, "net_profit_growth_lte"),
            financial_core_profit_deterioration_pct=_number(deterioration, "core_profit_growth_lte"),
            pledge_thresholds=_threshold_tuple(raw, "pledge_thresholds", section="long_research"),
            unlock_thresholds=_threshold_tuple(unlock, "thresholds", section="long_research.unlock"),
        )
    except ValueError as exc:
        raise ConfigurationError(f"long_research {exc}") from exc


def _keyword_tuple(
    raw: Mapping[str, object],
    key: str,
    *,
    section: str = "news_signal",
) -> tuple[str, ...]:
    values = raw.get(key)
    if not isinstance(values, list) or not values or any(not isinstance(value, str) for value in values):
        raise ConfigurationError(f"{section}.{key} must be a non-empty string list")
    keywords = tuple(value.strip() for value in values)
    if any(not value or len(value) > 24 for value in keywords):
        raise ConfigurationError(f"{section}.{key} contains an invalid keyword")
    if len(keywords) > 100:
        raise ConfigurationError(f"{section}.{key} exceeds 100 keywords")
    return keywords


def _threshold_tuple(
    raw: Mapping[str, object],
    key: str,
    *,
    section: str,
) -> tuple[float, float, float]:
    values = raw.get(key)
    if (
        not isinstance(values, list)
        or len(values) != 3
        or any(not isinstance(value, (int, float)) or isinstance(value, bool) for value in values)
        or any(not math.isfinite(float(value)) for value in values)
    ):
        raise ConfigurationError(f"{section}.{key} must contain three finite numbers")
    return (float(values[0]), float(values[1]), float(values[2]))


__all__ = [
    "LoadBlacklistCodes",
    "LoadLongWatchlist",
    "LoadProfileStrategySettings",
    "LoadStrategySettings",
]
