"""Read and write split configuration documents in isolated tests."""

import json
import shutil
from pathlib import Path

from tests.helpers.shared.configuration import PROJECT_ROOT

RUNTIME_CONFIG = PROJECT_ROOT / "config" / "runtime.json"

_RUNTIME_FILES = {
    "delivery.json": ("server", "api"),
    "scheduler.json": ("pipeline", "gpt"),
    "market_data.json": ("market_data",),
    "cache.json": ("cache_policy",),
    "performance.json": ("performance_budgets",),
    "sqlite.json": ("sqlite_policy",),
    "deepseek.json": ("deepseek",),
}
_STRATEGY_FILES = {
    "selection.json": ("selection", "prediction_targets"),
    "filter.json": ("hard_filters",),
    "scoring.json": (
        "company_scoring",
        "fusion",
        "board_local_strategy_weights",
        "local_component_weights",
        "feature_component_weights",
        "tomorrow_tail_signal",
        "market_regime",
        "dimension_weights",
    ),
    "risk.json": ("risk_rules",),
    "features.json": ("model_contracts", "factor_index", "factor_contract", "news_signal"),
    "long.json": ("long_research",),
}


def _merged_config(root_name: str, section_files: dict[str, tuple[str, ...]]) -> dict[str, object]:
    config_dir = PROJECT_ROOT / "config"
    result: dict[str, object] = json.loads((config_dir / root_name).read_text(encoding="utf-8"))
    for filename in section_files:
        result.update(json.loads((config_dir / filename).read_text(encoding="utf-8")))
    return result


def _write_split_config(
    tmp_path: Path,
    root_name: str,
    raw: dict[str, object],
    section_files: dict[str, tuple[str, ...]],
) -> Path:
    config_dir = tmp_path / "config"
    if not config_dir.exists():
        shutil.copytree(PROJECT_ROOT / "config", config_dir)
    owned = {key for keys in section_files.values() for key in keys}
    (config_dir / root_name).write_text(
        json.dumps({key: value for key, value in raw.items() if key not in owned}),
        encoding="utf-8",
    )
    for filename, keys in section_files.items():
        (config_dir / filename).write_text(
            json.dumps({key: raw[key] for key in keys if key in raw}),
            encoding="utf-8",
        )
    return config_dir / root_name


def RuntimeDocument() -> dict[str, object]:
    raw = _merged_config("runtime.json", _RUNTIME_FILES)
    market = raw["market_data"]
    assert isinstance(market, dict)
    market["cache_policy"] = raw.pop("cache_policy")
    return raw


def WriteRuntimeConfig(tmp_path: Path, raw: dict[str, object]) -> Path:
    market = raw.get("market_data")
    if isinstance(market, dict) and "cache_policy" in market:
        raw = dict(raw)
        market = dict(market)
        raw["market_data"] = market
        raw["cache_policy"] = market.pop("cache_policy")
    return _write_split_config(tmp_path, "runtime.json", raw, _RUNTIME_FILES)


def StrategyDocument() -> dict[str, object]:
    return _merged_config("strategy.json", _STRATEGY_FILES)


def WriteStrategyConfig(tmp_path: Path, raw: dict[str, object]) -> Path:
    return _write_split_config(tmp_path, "strategy.json", raw, _STRATEGY_FILES)
