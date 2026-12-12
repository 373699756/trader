from __future__ import annotations

import hashlib
from copy import deepcopy

import json


import numpy as np

import pytest


from scripts.training.models.model_fingerprints import BuildModelFingerprints, ProjectLightgbmModel

from tests.helpers.training.scripts.training_model_fingerprints import (
    ModelComponent,
    BuildModelDocuments,
    WriteModelDocuments,
    fitted_models as fitted_models,
    models_by_profile as models_by_profile,
)


def _fingerprints(root, profile):
    event_values = {(profile, "tomorrow"): (0.3, 0.7), (profile, "d25"): (0.4, 0.6)}
    return BuildModelFingerprints(root, (profile,), event_values)


@pytest.mark.parametrize("strategy", ("tomorrow", "d25"))
def test_each_strategy_fingerprint_includes_only_its_own_event_model(tmp_path, strategy):
    model, metadata = BuildModelDocuments("v3", None)
    WriteModelDocuments(tmp_path, "v3", model, metadata)
    original = _fingerprints(tmp_path, "v3")
    events = {("v3", "tomorrow"): (0.3, 0.7), ("v3", "d25"): (0.4, 0.6)}
    events[("v3", strategy)] = (0.1, 0.9)
    changed = BuildModelFingerprints(tmp_path, ("v3",), events)
    assert tuple(item["strategy"] for item in changed) == ("tomorrow", "d25")
    assert [item["strategy"] for item, before in zip(changed, original, strict=True) if item != before] == [strategy]


def test_thread_metadata_keeps_real_rank_and_regression_fingerprints_equal_without_source_writes(tmp_path, fitted_models):
    profile = fitted_models.profile
    model, metadata = BuildModelDocuments(profile, fitted_models.two_threads)
    WriteModelDocuments(tmp_path, profile, model, metadata)
    source = {path: path.read_bytes() for path in tmp_path.rglob("*.json")}
    original = _fingerprints(tmp_path, profile)
    assert {path: path.read_bytes() for path in source} == source
    model, metadata = BuildModelDocuments(profile, fitted_models.single_thread)
    WriteModelDocuments(tmp_path, profile, model, metadata)
    source = {path: path.read_bytes() for path in source}
    assert _fingerprints(tmp_path, profile) == original
    assert {path: path.read_bytes() for path in source} == source


def test_semantic_projection_preserves_every_sdk_dump_field_and_all_iterations(fitted_models):
    import lightgbm as lgb

    booster = lgb.Booster(model_str=fitted_models.two_threads)
    expected = booster.dump_model(num_iteration=-1)
    projected = ProjectLightgbmModel(fitted_models.two_threads)
    assert projected == expected
    assert len(projected["tree_info"]) == 4
    assert projected["feature_names"] == ["price", "volume", "industry"]
    assert projected["feature_infos"]["industry"]["values"]
    assert projected["objective"].startswith("lambdarank" if fitted_models.profile == "v1" else "regression")


@pytest.mark.parametrize("mutation", (
    "leaf",
    "trees",
    "iteration",
    "transformer_means",
    "transformer_scales",
    "calibration_intercept",
    "calibration_slope",
    "metric",
))
def test_every_real_tree_and_other_numeric_change_remains_exact(tmp_path, fitted_models, mutation):
    profile = fitted_models.profile
    model, metadata = BuildModelDocuments(profile, fitted_models.two_threads)
    WriteModelDocuments(tmp_path, profile, model, metadata)
    original = _fingerprints(tmp_path, profile)
    component = ModelComponent(profile, model)
    if mutation in {"leaf", "trees"}:
        component["rank_model" if profile == "v1" else "lightgbm_model"] = (
            fitted_models.changed_leaf if mutation == "leaf" else fitted_models.fewer_trees
        )
    elif mutation == "iteration":
        component["rank_iterations" if profile == "v1" else "lightgbm_best_iteration"] = 3
    elif mutation in {"transformer_means", "transformer_scales"}:
        component[mutation][0] = float(np.nextafter(component[mutation][0], np.inf))
    elif mutation == "metric":
        report = metadata["validation_report"]
        metrics = report["validation"] if profile == "v1" else report["prediction_metrics"]
        metrics["mean_absolute_error"] = float(np.nextafter(metrics["mean_absolute_error"], np.inf))
    else:
        component[mutation] = float(np.nextafter(component[mutation], np.inf))
    WriteModelDocuments(tmp_path, profile, model, metadata)
    changed = _fingerprints(tmp_path, profile)
    assert changed[0] == original[0]
    assert changed[1] != original[1]


@pytest.mark.parametrize("field", ("ridge_intercept", "ridge_coefficients"))
def test_v1_ridge_component_is_not_lost_by_rank_projection(tmp_path, models_by_profile, field):
    model, metadata = BuildModelDocuments("v1", models_by_profile["v1"].two_threads)
    WriteModelDocuments(tmp_path, "v1", model, metadata)
    original = _fingerprints(tmp_path, "v1")
    if field == "ridge_coefficients":
        model["components"][field][1] = float(np.nextafter(model["components"][field][1], np.inf))
    else:
        model["components"][field] = float(np.nextafter(model["components"][field], np.inf))
    WriteModelDocuments(tmp_path, "v1", model, metadata)
    assert _fingerprints(tmp_path, "v1") != original


@pytest.mark.parametrize("mutation", ("thread_metadata", "leaf", "calibration"))
def test_v2_projects_every_industry_independently(tmp_path, models_by_profile, mutation):
    models = models_by_profile["v2"]
    model, metadata = BuildModelDocuments("v2", models.two_threads)
    WriteModelDocuments(tmp_path, "v2", model, metadata)
    original = _fingerprints(tmp_path, "v2")
    other = model["industries"]["other"]
    if mutation == "calibration":
        other["calibration_slope"] = float(np.nextafter(other["calibration_slope"], np.inf))
    else:
        other["lightgbm_model"] = models.single_thread if mutation == "thread_metadata" else models.changed_leaf
    WriteModelDocuments(tmp_path, "v2", model, metadata)
    assert (_fingerprints(tmp_path, "v2") == original) is (mutation == "thread_metadata")


@pytest.mark.parametrize("invalid", (None, 17, "", "not a LightGBM model"))
def test_invalid_lightgbm_is_an_explicit_error_without_raw_text_fallback(tmp_path, fitted_models, invalid):
    profile = fitted_models.profile
    model, metadata = BuildModelDocuments(profile, fitted_models.two_threads)
    component = model["components"] if profile == "v1" else model["industries"]["other"]
    component["rank_model" if profile == "v1" else "lightgbm_model"] = invalid
    WriteModelDocuments(tmp_path, profile, model, metadata)
    with pytest.raises(ValueError, match="training_alignment_lightgbm_model_invalid"):
        _fingerprints(tmp_path, profile)


@pytest.mark.parametrize("profile", ("v3", "v5"))
def test_ridge_and_tcn_keep_their_entire_existing_model_and_metric_values(tmp_path, profile):
    model, metadata = BuildModelDocuments(profile, None)
    WriteModelDocuments(tmp_path, profile, model, metadata)
    report = metadata["validation_report"]
    components = {"final": model["industries"], "diagnostic": metadata["final_fit"]["diagnostic_model"]["industries"]}
    numeric = json.dumps(((0.4, 0.6), components, report), ensure_ascii=True, sort_keys=True, allow_nan=False).encode()
    expected = hashlib.sha256(numeric).hexdigest()
    original = _fingerprints(tmp_path, profile)
    assert original[0]["model_values_and_metrics_sha256"] == hashlib.sha256(b"[0.3, 0.7]").hexdigest()
    assert original[1]["model_values_and_metrics_sha256"] == expected
    component = model["industries"]["other"]
    values = component["ridge_coefficients"] if profile == "v3" else component["tcn_network"]["weights"][0]["values"]
    values[0] = float(np.nextafter(values[0], np.inf))
    WriteModelDocuments(tmp_path, profile, model, metadata)
    assert _fingerprints(tmp_path, profile) != original


@pytest.mark.parametrize("profile", ("v1", "v2", "v3", "v5"))
def test_final_diagnostic_weights_change_fingerprint_and_reject_benchmark_with_final_and_metrics_unchanged(
    tmp_path, models_by_profile, profile,
):
    from scripts.training.jobs.training_performance import SummarizeTrainingBenchmark
    from tests.helpers.training.scripts.training_execution_performance import BuildBenchmarkResults, BenchmarkSummary

    text = models_by_profile[profile].two_threads if profile in {"v1", "v2"} else None
    model, metadata = BuildModelDocuments(profile, text)
    final_before = deepcopy(model)
    report_before = deepcopy(metadata["validation_report"])
    WriteModelDocuments(tmp_path, profile, model, metadata)
    original = _fingerprints(tmp_path, profile)
    diagnostic = (
        metadata["validation_report"]["diagnostic_head"] if profile == "v1"
        else metadata["final_fit"]["diagnostic_model"]["industries"]["main"]
    )
    if profile in {"v1", "v2"}:
        diagnostic["rank_model" if profile == "v1" else "lightgbm_model"] = models_by_profile[profile].changed_leaf
    else:
        weights = diagnostic["ridge_coefficients"] if profile == "v3" else diagnostic["tcn_network"]["weights"][0]["values"]
        weights[0] = float(np.nextafter(weights[0], np.inf))
    assert model == final_before
    if profile == "v1":
        assert metadata["validation_report"]["validation"] == report_before["validation"]
    else:
        assert metadata["validation_report"] == report_before
    WriteModelDocuments(tmp_path, profile, model, metadata)
    changed = _fingerprints(tmp_path, profile)
    assert changed[0] == original[0] and changed[1] != original[1]

    def replace_profile_fingerprints(run, fingerprints):
        by_strategy = {item["strategy"]: item for item in fingerprints}
        run["numeric_fingerprints"] = [
            by_strategy[item["strategy"]] if item["profile"] == profile else item
            for item in run["numeric_fingerprints"]
        ]

    results = BuildBenchmarkResults()
    for result in results:
        summary = BenchmarkSummary(result)
        runs = [summary["initial"], summary["repeat"], summary["sample_reuse"]["run"]]
        for run in runs:
            replace_profile_fingerprints(run, original)
    assert SummarizeTrainingBenchmark(results)["comparable"] is True
    for result in results:
        if ":candidate:" not in result.name:
            continue
        summary = BenchmarkSummary(result)
        for run in (summary["initial"], summary["repeat"], summary["sample_reuse"]["run"]):
            replace_profile_fingerprints(run, changed)
    comparison = SummarizeTrainingBenchmark(results)
    assert comparison["comparable"] is False
    assert comparison["timing_acceptance"] is False


@pytest.mark.parametrize("profile", ("v1", "v2", "v3", "v5"))
def test_final_numeric_projection_keeps_thread_metadata_and_date_policy_identity_separate(
    tmp_path, models_by_profile, profile,
):
    text = models_by_profile[profile].two_threads if profile in {"v1", "v2"} else None
    model, metadata = BuildModelDocuments(profile, text)
    WriteModelDocuments(tmp_path, profile, model, metadata)
    original = _fingerprints(tmp_path, profile)
    if profile == "v1":
        diagnostic = metadata["validation_report"]["diagnostic_head"]
        diagnostic["rank_model"] = models_by_profile[profile].single_thread
        diagnostic["split"] = {"label_cutoff": "2026-01-05"}
        metadata["training_input"]["final_fit"]["fit_dates"] = ["2026-11-03"]
        metadata["validation_report"]["evaluation_scope"] = "identity_checked_by_model_codec"
    else:
        evidence = metadata["final_fit"]
        diagnostic = evidence["diagnostic_model"]
        evidence["fit_dates"] = ["2026-11-03"]
        evidence["calibration_policy"] = "identity_checked_by_model_codec"
        evidence["plan_hash"] = "changed-identity"
        if profile == "v2":
            diagnostic["industries"]["main"]["lightgbm_model"] = models_by_profile[profile].single_thread
    diagnostic["content_hash"] = "changed-identity"
    WriteModelDocuments(tmp_path, profile, model, metadata)
    assert _fingerprints(tmp_path, profile) == original


@pytest.mark.parametrize("profile", ("v1", "v2", "v3", "v5"))
@pytest.mark.parametrize("diagnostic", (None, {}))
def test_final_schema_rejects_missing_diagnostic_payload_without_using_final_model(
    tmp_path, models_by_profile, profile, diagnostic,
):
    text = models_by_profile[profile].two_threads if profile in {"v1", "v2"} else None
    model, metadata = BuildModelDocuments(profile, text)
    if profile == "v1":
        metadata["validation_report"]["diagnostic_head"] = diagnostic
    else:
        metadata["final_fit"]["diagnostic_model"] = diagnostic
    WriteModelDocuments(tmp_path, profile, model, metadata)
    with pytest.raises(ValueError, match="training_alignment_.*model_document_invalid"):
        _fingerprints(tmp_path, profile)


@pytest.mark.parametrize("profile", ("v1", "v2", "v3", "v5"))
def test_historical_schema_is_rejected_without_changing_source_files(tmp_path, models_by_profile, profile):
    text = models_by_profile[profile].two_threads if profile in {"v1", "v2"} else None
    model, metadata = BuildModelDocuments(profile, text)
    WriteModelDocuments(tmp_path, profile, model, metadata)
    assert _fingerprints(tmp_path, profile)
    (metadata["training_input"] if profile == "v1" else metadata).pop("final_fit")
    WriteModelDocuments(tmp_path, profile, model, metadata)
    before = {path: path.read_bytes() for path in tmp_path.rglob("*.json")}
    with pytest.raises(ValueError, match="current_final_publication_required"):
        _fingerprints(tmp_path, profile)
    assert {path: path.read_bytes() for path in before} == before
