"""Real LightGBM semantics remain exact while fitting-only thread metadata is ignored."""

from __future__ import annotations

from collections.abc import Iterator, Mapping
from dataclasses import dataclass

import numpy as np
import pytest
from threadpoolctl import ThreadpoolController

from trader.recommendation.domain.scoring.profile_identity import ScoringProfileId
from trader.training.infra.d25.contracts import StandardD25Profile


@dataclass(frozen=True)
class _FittedModels:
    profile: str
    two_threads: str
    single_thread: str
    changed_leaf: str
    fewer_trees: str


def FitFingerprintModels(profile: ScoringProfileId) -> _FittedModels:
    import lightgbm as lgb

    labels = np.tile(np.arange(3), 32)
    width = len(StandardD25Profile(profile).heads[0].feature_manifest.names)
    features = np.random.default_rng(65).normal(size=(96, width))
    features[:, 0] += labels
    features[:, 2] = np.tile(np.arange(3), 32)
    dataset = lgb.Dataset(
        features,
        label=labels,
        group=[16] * 6 if profile == "v3" else None,
        feature_name=["price", "volume", "industry", *(f"x{i}" for i in range(width - 3))],
        categorical_feature=["industry"],
    )
    booster = lgb.train(
        {
            "objective": "lambdarank" if profile == "v3" else "multiclass",
            "num_class": 1 if profile == "v3" else 3,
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
        yield {profile: FitFingerprintModels(profile) for profile in ("v2", "v3")}


@pytest.fixture(scope="module", params=("v2", "v3"))
def fitted_models(request: pytest.FixtureRequest, models_by_profile: Mapping[str, _FittedModels]) -> _FittedModels:
    return models_by_profile[request.param]
