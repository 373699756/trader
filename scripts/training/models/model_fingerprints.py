"""Reload both strategy heads and compare model values independently of fit-only metadata."""

from __future__ import annotations

import hashlib
import json
from dataclasses import asdict
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from trader.infra.settings import RuntimeSettings
    from trader.recommendation.domain.scoring.profile_identity import ScoringProfileId


def LoadModelEvidence(
    runtime: RuntimeSettings, model_root: Path, profiles: tuple[ScoringProfileId, ...],
    *, d25_only: bool,
) -> tuple[list[dict[str, str]], dict[tuple[ScoringProfileId, str], object]]:
    from trader.recommendation.domain.publication.models import Strategy
    from trader.recommendation.infra.settings.loading import LoadPredictionTargets
    from trader.training.infra.d25.artifact import LoadD25ScoringProfile, ReadD25ProbabilityArtifact
    from trader.training.infra.d25.tree import D25TreeModel
    from trader.training.infra.tomorrow.artifact import LoadTomorrowProbabilityModel

    targets = LoadPredictionTargets(runtime.strategy_config_path)
    identities: list[dict[str, str]] = []
    values: dict[tuple[ScoringProfileId, str], object] = {}
    for profile in profiles:
        tomorrow = None if d25_only else LoadTomorrowProbabilityModel(
            model_root, profile, targets.for_profile(profile, Strategy.TOMORROW), project_root=runtime.project_root,
        )
        if tomorrow is not None:
            artifact = tomorrow.artifact
            identities.append({
                "profile": profile, "strategy": "tomorrow", "target": artifact.target.identity,
                "input_hash": artifact.history_snapshot_hash, "model_hash": tomorrow.identity,
            })
            values[(profile, "tomorrow")] = (
                *artifact.calibration_evidence.weights,
                ProjectLightgbmModel(artifact.lightgbm) if artifact.lightgbm is not None else
                asdict(artifact.logistic) if artifact.logistic is not None else
                asdict(artifact.tcn) if artifact.tcn is not None else None,
            )
        target = targets.for_profile(profile, Strategy.D25)
        loaded = LoadD25ScoringProfile(model_root, profile, target)
        model_hash = loaded.heads[Strategy.D25].predictor.model_hash
        d25 = ReadD25ProbabilityArtifact(loaded)
        publication, = loaded.publications
        if publication.probability_hash is None:
            raise ValueError("training_alignment_d25_probability_publication_missing")
        binding = d25.binding
        utility_model_hash, input_hash, metadata_hash, report_hash = _read_d25_utility_evidence(model_root, profile)
        if (utility_model_hash, input_hash, metadata_hash) != (
            binding.utility_hash, binding.input_hash, binding.utility_metadata_hash,
        ):
            raise ValueError("training_alignment_d25_utility_publication_changed")
        identities.append({
            "profile": profile, "strategy": "d25", "target": target.identity,
            "input_hash": input_hash, "model_hash": model_hash,
            "utility_model_hash": utility_model_hash, "utility_report_hash": report_hash,
            "probability_model_hash": publication.probability_hash,
        })
        values[(profile, "d25")] = (
            d25.calibration.weights,
            tuple(
                (key, ProjectLightgbmModel(model.tree) if isinstance(model, D25TreeModel) else asdict(model))
                for key, model in d25.industry_models
            ),
        )
    return identities, values


def _read_d25_utility_evidence(model_root: Path, profile: ScoringProfileId) -> tuple[str, str, str, str]:
    from trader.recommendation.domain.publication.models import Strategy

    if profile == "v1":
        from trader.infra.serialization.canonical import ContentHash
        from trader.training.infra.d25.v1.models import LearnedRankMetadataHash, ReadLearnedRankPair

        pair = ReadLearnedRankPair(model_root, strategies=(Strategy.D25,))
        head, = pair.heads
        metadata_hash = LearnedRankMetadataHash(pair.contract_hash, head.split, head.final_fit)
        report_hash = ContentHash((head.diagnostic.content_hash, head.split, head.validation, head.final_fit))
        return head.content_hash, pair.training_input_hash, metadata_hash, report_hash

    from trader.training.infra.d25.contracts import StandardD25Profile
    from trader.training.infra.model_bundles.profile_publication import InspectPublishedProfileBundles

    contract = StandardD25Profile(profile)
    bundle, = InspectPublishedProfileBundles(model_root / contract.output_directory, contract)
    return bundle.model_hash, bundle.training_input_hash, bundle.metadata_hash, bundle.report_hash


def _fingerprint_model_object(value: object) -> dict[str, object]:
    if not isinstance(value, dict):
        raise ValueError("training_alignment_model_document_invalid")
    result: dict[str, object] = {}
    for key, item in value.items():
        if not isinstance(key, str):
            raise ValueError("training_alignment_model_document_invalid")
        result[key] = item
    return result


def ProjectLightgbmModel(value: object) -> dict[str, object]:
    # Load only after checkout selection, just as the product predictor loads persisted models.
    from lightgbm import Booster
    from lightgbm.basic import LightGBMError

    if not isinstance(value, str) or not value.strip():
        raise ValueError("training_alignment_lightgbm_model_invalid")
    try:
        booster = Booster(model_str=value)
        # The SDK JSON contains every tree, objective, feature and categorical field, whereas
        # model_to_string also records fitting parameters such as num_threads. A nonpositive
        # iteration count explicitly includes all trees, independently of best_iteration.
        decoded: object = json.loads(json.dumps(booster.dump_model(num_iteration=-1), allow_nan=False))
    except (LightGBMError, TypeError, ValueError) as exc:
        raise ValueError("training_alignment_lightgbm_model_invalid") from exc
    return _fingerprint_model_object(decoded)


def _fingerprint_model_values(profile: ScoringProfileId, model: dict[str, object]) -> object:
    if profile == "v1":
        components = _fingerprint_model_object(model["components"])
        return {**components, "rank_model": ProjectLightgbmModel(components.get("rank_model"))}
    if profile == "v2":
        industries = _fingerprint_model_object(model["industries"])
        projected: dict[str, object] = {}
        for industry, value in industries.items():
            component = _fingerprint_model_object(value)
            projected[industry] = {
                **component,
                "lightgbm_model": ProjectLightgbmModel(component.get("lightgbm_model")),
            }
        return projected
    return model["industries"]


def BuildModelFingerprints(
    model_root: Path, profiles: tuple[ScoringProfileId, ...],
    event_values: dict[tuple[ScoringProfileId, str], object], *, d25_only: bool = False,
) -> tuple[dict[str, object], ...]:
    from trader.training.infra.d25.model_document import ReadD25ModelDocument

    fingerprints: list[dict[str, object]] = []
    metric_fields = (
        "prediction_metrics",
        "industry_prediction_metrics",
        "calibration_metrics",
        "rejected_industries",
        "evaluation_coverage",
        "target_metrics",
        "training_rows",
        "validation_rows",
    )
    for profile in profiles:
        directory = model_root / profile / "d25"
        path = directory / "metadata.json"
        if path.stat().st_size > 32 * 1024**2:
            raise ValueError("training_alignment_model_document_too_large")
        metadata = _fingerprint_model_object(json.loads(path.read_text(encoding="utf-8")))
        training = metadata.get("training_input") if profile == "v1" else metadata
        if not isinstance(training, dict) or "final_fit" not in training:
            raise ValueError("training_alignment_current_final_publication_required")
        model = dict(ReadD25ModelDocument(directory / "model.json").utility)
        report = metadata["validation_report"]
        if not isinstance(report, dict):
            raise ValueError("training_alignment_validation_report_invalid")
        components = _fingerprint_model_values(profile, model)
        # Project both current estimators; date plans and calibration policy belong
        # to bundle identity rather than the numeric alignment fingerprint.
        if profile == "v1":
            diagnostic = _fingerprint_model_object(report.get("diagnostic_head"))
            fields = _fingerprint_model_object(model["components"])
            if not fields.keys() <= diagnostic.keys():
                raise ValueError("training_alignment_diagnostic_model_document_invalid")
            diagnostic_values = _fingerprint_model_values(profile, {
                "components": {name: diagnostic[name] for name in fields},
            })
            components = {"final": components, "diagnostic": diagnostic_values}
        else:
            final_fit = _fingerprint_model_object(metadata.get("final_fit"))
            diagnostic = _fingerprint_model_object(final_fit.get("diagnostic_model"))
            if "industries" not in diagnostic:
                raise ValueError("training_alignment_diagnostic_model_document_invalid")
            components = {"final": components, "diagnostic": _fingerprint_model_values(profile, diagnostic)}
        metrics = report["validation"] if profile == "v1" else {field: report[field] for field in metric_fields}
        strategies: list[tuple[str, object]] = [("d25", (event_values[(profile, "d25")], components, metrics))]
        if not d25_only:
            strategies.insert(0, ("tomorrow", event_values[(profile, "tomorrow")]))
        for strategy, values in strategies:
            numeric = json.dumps(values, ensure_ascii=True, sort_keys=True, allow_nan=False).encode()
            fingerprints.append({
                "profile": profile,
                "strategy": strategy,
                "model_values_and_metrics_sha256": hashlib.sha256(numeric).hexdigest(),
            })
    return tuple(fingerprints)
