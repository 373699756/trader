"""Real LightGBM semantics remain exact while fitting-only thread metadata is ignored."""

from __future__ import annotations

import json
from collections.abc import Iterator, Mapping
from copy import deepcopy
from dataclasses import dataclass
from pathlib import Path

import numpy as np
import pytest
from threadpoolctl import ThreadpoolController

from trader.training.infra.d25.model_document import D25ModelDocument, EncodeD25ModelDocument


@dataclass(frozen=True)
class _FittedModels:
    profile: str
    two_threads: str
    single_thread: str
    changed_leaf: str
    fewer_trees: str


def FitFingerprintModels(profile: str) -> _FittedModels:
    import lightgbm as lgb

    labels = np.tile(np.arange(4), 24)
    features = np.random.default_rng(65).normal(size=(96, 3))
    features[:, 0] += labels
    features[:, 2] = np.tile(np.arange(3), 32)
    regression = features[:, 0] * 0.3 - features[:, 1] * 0.7 + (features[:, 2] == 1) * 0.2
    dataset = lgb.Dataset(
        features,
        label=labels if profile == "v1" else regression,
        group=[16] * 6 if profile == "v1" else None,
        feature_name=["price", "volume", "industry"],
        categorical_feature=["industry"],
    )
    booster = lgb.train(
        {
            "objective": "lambdarank" if profile == "v1" else "regression",
            "num_threads": 2,
            "num_leaves": 5,
            "min_data_in_leaf": 2,
            "learning_rate": 0.2,
            "deterministic": True,
            "force_col_wise": True,
            "verbosity": -1,
            "seed": 65,
        },
        dataset,
        num_boost_round=4,
        keep_training_booster=True,
    )
    original = booster.model_to_string(num_iteration=-1)
    fewer_trees = booster.model_to_string(num_iteration=3)
    predictions = booster.predict(features, num_threads=1)
    booster.reset_parameter({"num_threads": 1})
    single_thread = booster.model_to_string(num_iteration=-1)
    assert "[num_threads: 2]" in original and "[num_threads: 1]" in single_thread
    assert original != single_thread
    np.testing.assert_array_equal(booster.predict(features, num_threads=1), predictions)
    changed = lgb.Booster(model_str=original)
    leaf = changed.get_leaf_output(0, 0)
    changed.set_leaf_output(0, 0, float(np.nextafter(leaf, np.inf)))
    changed_leaf = changed.model_to_string(num_iteration=-1)
    assert changed.dump_model(num_iteration=-1) != booster.dump_model(num_iteration=-1)
    return _FittedModels(profile, original, single_thread, changed_leaf, fewer_trees)


@pytest.fixture(scope="module")
def models_by_profile() -> Iterator[dict[str, _FittedModels]]:
    from importlib import import_module

    # Capture the native backend after it has loaded so the fixture limits still apply.
    import_module("lightgbm")
    with ThreadpoolController().limit(limits=1):
        yield {profile: FitFingerprintModels(profile) for profile in ("v1", "v2")}


@pytest.fixture(scope="module", params=("v1", "v2"))
def fitted_models(request: pytest.FixtureRequest, models_by_profile: Mapping[str, _FittedModels]) -> _FittedModels:
    return models_by_profile[request.param]


def BuildModelDocuments(profile: str, model_text: str | None) -> tuple[dict[str, object], dict[str, object]]:
    common = {
        "transformer_means": [0.0, 0.1, 0.2],
        "transformer_scales": [1.0, 2.0, 3.0],
        "calibration_intercept": 0.01,
        "calibration_slope": 1.1,
    }
    metrics = {
        "source_rows": 96,
        "predicted_rows": 24,
        "covered_codes": 6,
        "covered_dates": 4,
        "covered_industries": 1,
        "mean_absolute_error": 0.01,
        "root_mean_squared_error": 0.02,
        "mean_daily_rank_ic": 0.3,
        "mean_daily_ndcg_at_6": 0.7,
    }
    if profile == "v1":
        components = {
            **common,
            "ridge_intercept": 0.02,
            "ridge_coefficients": [0.1, -0.2, 0.3],
            "rank_model": model_text,
            "rank_iterations": 4,
        }
        return {"components": components}, {
            "training_input": {"final_fit": {"fit_dates": ["2026-11-04"]}},
            "validation_report": {"validation": metrics, "diagnostic_head": {
                **deepcopy(components), "split": {"label_cutoff": "2026-01-06"},
            }},
        }
    report = {
        "prediction_metrics": metrics,
        "industry_prediction_metrics": {"main": metrics},
        "calibration_metrics": {"main": {"intercept": 0.01, "slope": 1.1}},
        "rejected_industries": [],
        "evaluation_coverage": {"candidate_training_rows": 96, "predicted_rows": 24},
        "target_metrics": {"net_utility": {"count": 96, "mean": 0.01, "standard_deviation": 0.03}},
        "training_rows": 96,
        "validation_rows": 24,
    }
    if profile == "v2":
        component = {**common, "lightgbm_model": model_text, "lightgbm_best_iteration": 4}
    elif profile == "v3":
        component = {**common, "ridge_intercept": 0.02, "ridge_coefficients": [0.1, -0.2, 0.3]}
    else:
        component = {**common, "tcn_network": {
            "contract": "fixture-sequence",
            "architecture": "fixture-tcn",
            "hidden_channels": 1,
            "compute_dtype": "float32",
            "dropout": 0.1,
            "weights": [{"name": "output.weight", "shape": [1, 1], "values": [0.2]}],
        }}
    model: dict[str, object] = {"industries": {"main": component, "other": dict(component)}}
    return model, {
        "validation_report": report,
        "final_fit": {
            "diagnostic_model": deepcopy(model), "fit_dates": ["2026-11-04"],
            "calibration_policy": "frozen_recent_diagnostic_model_transfer",
        },
    }


def WriteModelDocuments(
    root: Path, profile: str, model: Mapping[str, object], metadata: Mapping[str, object],
) -> None:
    directory = root / profile / "d25"
    directory.mkdir(parents=True, exist_ok=True)
    document = EncodeD25ModelDocument(D25ModelDocument(model))
    (directory / "model.json").write_text(json.dumps(document, allow_nan=False), encoding="utf-8")
    (directory / "metadata.json").write_text(json.dumps(metadata, allow_nan=False), encoding="utf-8")


def ModelComponent(profile: str, model: Mapping[str, object]) -> dict[str, object]:
    if profile == "v1":
        component = model["components"]
    else:
        industries = model["industries"]
        assert isinstance(industries, dict)
        component = industries["main"]
    assert isinstance(component, dict)
    return component
