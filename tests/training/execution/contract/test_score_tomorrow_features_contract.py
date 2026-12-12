from __future__ import annotations

from dataclasses import fields
from pathlib import Path

from trader.training.application.tomorrow_feature_contracts import TomorrowPointInTimeFeatureBatch

ROOT = Path(__file__).resolve().parents[4]


def test_point_in_time_features_keep_families_and_no_io_dependencies() -> None:
    domain = (ROOT / "src/trader/training/domain/evaluation/tomorrow_features.py").read_text(encoding="utf-8")
    application = (ROOT / "src/trader/training/application/tomorrow_features.py").read_text(encoding="utf-8")
    models = (ROOT / "src/trader/training/application/tomorrow_feature_contracts.py").read_text(encoding="utf-8")
    combined = domain + application + models

    batch = {field.name: field for field in fields(TomorrowPointInTimeFeatureBatch)}
    assert {"trade_date", "observed_at", "input_hash", "context_hash", "rows"} <= batch.keys()
    assert batch["content_hash"].init is False
    assert batch["production_authority"].default is False
    for token in (
        "residual_reversal",
        "residual_momentum",
        "overnight",
        "intraday",
        "tail",
    ):
        assert token in combined
    assert "TomorrowPointInTimeFeatureBuilder" in combined
    for forbidden in ("trader.bootstrap", "trader.web", "requests", "sqlite3"):
        assert forbidden not in combined


def test_tomorrow_feature_modules_do_not_import_production_or_io_boundaries() -> None:
    domain = (ROOT / "src/trader/training/domain/evaluation/tomorrow_features.py").read_text(encoding="utf-8")
    application = (ROOT / "src/trader/training/application/tomorrow_features.py").read_text(encoding="utf-8")

    for forbidden in ("trader.infra", "trader.web", "flask", "deepseek", "requests", "sqlite3"):
        assert forbidden not in domain.lower()
        assert forbidden not in application.lower()
