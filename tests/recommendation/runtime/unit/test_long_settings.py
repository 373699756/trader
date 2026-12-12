from __future__ import annotations

import json

import pytest

from tests.helpers.recommendation.config_documents import StrategyDocument, WriteStrategyConfig
from tests.helpers.shared.configuration import PROJECT_ROOT
from trader.infra.settings import ConfigurationError
from trader.recommendation.infra.settings.loading import LoadLongWatchlist, LoadStrategySettings


def _long_watchlist_config(groups: list[tuple[str, list[str]]]) -> dict[str, object]:
    codes = tuple(code for _category, group_codes in groups for code in group_codes)
    return {
        "items": [
            {
                "code": code,
                "name": f"测试{code}",
                "industry": "测试行业",
                "target_price": None,
                "selected_on": "2026-10-31",
                "selection_price": 10.0,
            }
            for code in dict.fromkeys(codes)
        ],
        "groups": [
            {
                "name": f"测试组{index}",
                "category": category,
                "codes": group_codes,
                "sections": [{"source_section": "current_leaders", "codes": group_codes}],
            }
            for index, (category, group_codes) in enumerate(groups)
        ],
    }


def test_long_watchlist_group_limits_are_enforced(tmp_path) -> None:
    raw = _long_watchlist_config(
        [
            ("low_price_potential", ["000001"] * 9),
            ("low_price_potential", ["000002"]),
        ]
    )
    changed_path = tmp_path / "long_watchlist.json"
    changed_path.write_text(json.dumps(raw, ensure_ascii=False), encoding="utf-8")

    with pytest.raises(ConfigurationError, match="cannot contain more than 8 codes"):
        LoadLongWatchlist(changed_path)


@pytest.mark.parametrize(
    ("field", "value", "message"),
    (("selected_on", "not-a-date", "selected_on"), ("selection_price", 0, "selection_price")),
)
def test_long_watchlist_rejects_invalid_selection_anchor(tmp_path, field, value, message) -> None:
    raw = _long_watchlist_config(
        [
            ("low_price_potential", ["000001"]),
            ("low_price_potential", ["000002"]),
        ]
    )
    raw["items"][0][field] = value
    changed_path = tmp_path / "long_watchlist.json"
    changed_path.write_text(json.dumps(raw, ensure_ascii=False), encoding="utf-8")

    with pytest.raises(ConfigurationError, match=message):
        LoadLongWatchlist(changed_path)


def test_long_watchlist_low_price_groups_reject_duplicate_codes(tmp_path) -> None:
    raw = _long_watchlist_config(
        [
            ("low_price_potential", ["000001"]),
            ("low_price_potential", ["000002"]),
        ]
    )
    low_price_groups = [group for group in raw["groups"] if group["category"] == "low_price_potential"]
    low_price_groups[1]["codes"][0] = low_price_groups[0]["codes"][0]
    low_price_groups[1]["sections"][0]["codes"][0] = low_price_groups[0]["codes"][0]
    changed_path = tmp_path / "long_watchlist.json"
    changed_path.write_text(json.dumps(raw, ensure_ascii=False), encoding="utf-8")

    with pytest.raises(ConfigurationError, match="cannot contain duplicate codes"):
        LoadLongWatchlist(changed_path)


def test_long_watchlist_rejects_codes_repeated_across_any_groups(tmp_path) -> None:
    raw = _long_watchlist_config(
        [
            ("low_price_potential", ["000001"]),
            ("low_price_potential", ["000002"]),
            ("chokepoint", ["000003"]),
        ]
    )
    raw["groups"][2]["codes"][0] = raw["groups"][0]["codes"][0]
    raw["groups"][2]["sections"][0]["codes"][0] = raw["groups"][0]["codes"][0]
    changed_path = tmp_path / "long_watchlist.json"
    changed_path.write_text(json.dumps(raw, ensure_ascii=False), encoding="utf-8")

    with pytest.raises(ConfigurationError, match="cannot repeat across groups"):
        LoadLongWatchlist(changed_path)


def test_long_watchlist_rejects_unknown_source_section(tmp_path) -> None:
    raw = _long_watchlist_config(
        [
            ("low_price_potential", ["000001"]),
            ("low_price_potential", ["000002"]),
        ]
    )
    raw["groups"][0]["source_section"] = "ad_hoc"
    changed_path = tmp_path / "long_watchlist.json"
    changed_path.write_text(json.dumps(raw, ensure_ascii=False), encoding="utf-8")

    with pytest.raises(ConfigurationError, match="source_section"):
        LoadLongWatchlist(changed_path)


@pytest.mark.parametrize("removed", ("announcements", "forward_days"))
def test_unused_long_research_parameters_are_rejected(tmp_path, removed):
    raw = StrategyDocument()
    if removed == "announcements":
        raw["long_research"]["announcements"] = {"lookback_days": 180, "maximum_rows": 100}
    else:
        raw["long_research"]["unlock"]["forward_days"] = 180
    with pytest.raises(ConfigurationError, match="unknown keys"):
        LoadStrategySettings(WriteStrategyConfig(tmp_path, raw))


def test_long_research_contract_is_required_and_hashes_company_policy_changes(tmp_path) -> None:
    source = PROJECT_ROOT / "config" / "strategy.json"
    baseline = LoadStrategySettings(source)
    raw = StrategyDocument()
    raw["company_scoring"]["enabled"] = True
    changed_path = WriteStrategyConfig(tmp_path, raw)

    changed = LoadStrategySettings(changed_path)

    assert changed.strategy_version != baseline.strategy_version

    del raw["long_research"]
    changed_path = WriteStrategyConfig(tmp_path, raw)
    with pytest.raises(ConfigurationError, match="long.long_research is required"):
        LoadStrategySettings(changed_path)


def test_long_factor_index_cannot_hide_a_provider_placeholder(tmp_path) -> None:
    raw = StrategyDocument()
    raw["factor_index"]["value_score"]["formula"] = "provider supplied 0-100"
    changed_path = WriteStrategyConfig(tmp_path, raw)

    with pytest.raises(ConfigurationError, match="value_score.formula"):
        LoadStrategySettings(changed_path)
