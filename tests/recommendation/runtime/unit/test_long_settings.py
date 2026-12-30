from __future__ import annotations

import json
from datetime import date, datetime
from pathlib import Path

import pytest

from tests.helpers.recommendation.config_documents import StrategyDocument, WriteStrategyConfig
from tests.helpers.shared.configuration import PROJECT_ROOT
from trader.infra.settings import ConfigurationError
from trader.recommendation.infra.policy_settings import BuildLongItemDefinitions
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


def _filing_config(tmp_path: Path, changes: dict[str, object], *, member: int = 0) -> Path:
    raw = _long_watchlist_config([
        ("low_price_potential", ["000001"]),
        ("low_price_potential", ["000002"]),
        ("future_growth", ["000003"]),
    ])
    items = raw["items"]
    assert isinstance(items, list)
    items[member]["filing"] = {
        "source": "发行人三季报，第 4 页",
        "report_date": "2026-09-30",
        "disclosed_at": "2026-10-15T22:00:00Z",
        "verified_at": "2026-10-16T09:00:00+08:00",
        **changes,
    }
    path = tmp_path / "long_watchlist.json"
    path.write_text(json.dumps(raw), encoding="utf-8")
    return path


def test_long_filing_reaches_low_price_item_without_changing_selection(tmp_path: Path) -> None:
    path = _filing_config(tmp_path, {
        "cash_flow": 0,
        "previous_cash_flow": None,
        "quarter_core_profit": -15,
        "quarter_revenue_growth_pct": -5.5,
        "positive_bases_confirmed": True,
        "book_value_per_share": -0.05,
    })
    watchlist = LoadLongWatchlist(path)
    first, second, third = BuildLongItemDefinitions(watchlist)
    assert (first.code, first.selected_on, first.selection_price) == ("000001", date(2026, 10, 31), 10.0)
    assert second.filing is third.filing is None
    filing = first.filing
    assert filing is not None and filing is watchlist.items[0].filing
    assert filing.report_date == date(2026, 9, 30)
    assert filing.disclosed_at.isoformat() == "2026-10-16T06:00:00+08:00"
    assert filing.verified_at == datetime.fromisoformat("2026-10-16T09:00:00+08:00")
    assert filing.cash_flow == 0 and filing.previous_cash_flow is None and filing.debt_ratio_pct is None
    assert filing.quarter_core_profit == -15 and filing.quarter_revenue_growth_pct == -5.5
    assert filing.positive_bases_confirmed
    assert filing.book_value_per_share == -0.05


@pytest.mark.parametrize("changes", [
    {"source": "  "},
    {"report_date": "2026-09-29"},
    {"disclosed_at": "2026-09-29T12:00:00+08:00"},
    {"verified_at": "2026-10-16T05:59:59+08:00"},
    {"verified_at": "2026-10-16T09:00:00"},
    {"cash_flow": True},
    {"previous_cash_flow": float("inf")},
    {"previous_debt_ratio_pct": -1},
    {"debt_ratio_pct": -1},
    {"revenue_growth_pct": 12},
    {"prior_quarter_core_growth_pct": 0, "positive_bases_confirmed": False},
    {"positive_bases_confirmed": 1},
    {"review_status": "pass"},
])
def test_long_filing_rejects_invalid_evidence(tmp_path: Path, changes: dict[str, object]) -> None:
    with pytest.raises(ConfigurationError, match="filing|positive_bases_confirmed"):
        LoadLongWatchlist(_filing_config(tmp_path, changes))


def test_long_filing_cannot_change_other_categories(tmp_path: Path) -> None:
    with pytest.raises(ConfigurationError, match="low_price_potential"):
        LoadLongWatchlist(_filing_config(tmp_path, {"cash_flow": 1}, member=2))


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
