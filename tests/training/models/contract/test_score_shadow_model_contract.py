from __future__ import annotations

from dataclasses import fields
from pathlib import Path

from tests.helpers.shared.document import ReadDocumentText
from trader.training.application.shadow_model_report import SHADOW_EMBARGO_DATES, ShadowModelReport

ROOT = Path(__file__).resolve().parents[4]


def test_batch_three_contract_freezes_walk_forward_models_and_calibration() -> None:
    strategy = " ".join(ReadDocumentText("c").split())
    models = (ROOT / "src/trader/training/application/shadow_model_report.py").read_text(encoding="utf-8")
    scoring = (ROOT / "src/trader/training/application/shadow_model_evaluation.py").read_text(encoding="utf-8")
    report_source = (ROOT / "src/trader/training/infra/research/shadow_model_reports.py").read_text(encoding="utf-8")
    combined = models + scoring + report_source
    pyproject = (ROOT / "pyproject.toml").read_text(encoding="utf-8")

    assert "production_authority=false" in strategy
    report = {field.name: field for field in fields(ShadowModelReport)}
    assert {"spec_hash", "feature_hash", "folds", "predictions"} <= report.keys()
    assert report["content_hash"].init is False
    assert report["production_authority"].default is False
    assert report["status"].default == "exploratory"
    for token in (
        "expanding",
        "rolling_252",
        "max_depth=3",
        "num_leaves=7",
        "min_data_in_leaf=20",
        "affine",
        "platt",
    ):
        assert token in combined.replace('"', "").replace(": ", "=")
    assert SHADOW_EMBARGO_DATES == (("tomorrow", 1), ("d25", 25))
    assert "TomorrowShadowModelEvaluator" in combined
    assert "ShadowModelReportIndex" in combined
    assert '"lightgbm>=4.7,<5"' in pyproject


def test_shadow_model_modules_remain_outside_production_and_io_boundaries() -> None:
    bootstrap = (ROOT / "src/trader/bootstrap.py").read_text(encoding="utf-8").lower()
    application = (
        (ROOT / "src/trader/training/application/shadow_model_evaluation.py").read_text(encoding="utf-8").lower()
    )
    domain = (ROOT / "src/trader/training/domain/evaluation/shadow_calibration.py").read_text(encoding="utf-8").lower()
    lightgbm = (ROOT / "src/trader/training/infra/research/lightgbm_shadow.py").read_text(encoding="utf-8").lower()

    assert "scoretomorrowshadowmodels" not in bootstrap
    for forbidden in ("trader.infra", "trader.web", "flask", "deepseek", "requests", "sqlite3"):
        assert forbidden not in application
        assert forbidden not in domain
    assert "import lightgbm" in lightgbm
