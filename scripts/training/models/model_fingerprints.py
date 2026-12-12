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
    from trader.infra.serialization.canonical import CanonicalValue, ContentHash
    from trader.recommendation.domain.publication.models import Strategy
    from trader.recommendation.infra.settings.loading import LoadPredictionTargets
    from trader.training.infra.d25.probability_model import LoadD25ScoringProfile, ReadD25ProbabilityModel
    from trader.training.infra.d25.tree import D25TreeModel
    from trader.training.infra.tomorrow.probability_model import LoadTomorrowProbabilityModel

    targets = LoadPredictionTargets(runtime.strategy_config_path)
    identities: list[dict[str, str]] = []
    values: dict[tuple[ScoringProfileId, str], object] = {}
    for profile in profiles:
        tomorrow = None if d25_only else LoadTomorrowProbabilityModel(
            model_root, profile, targets.for_profile(profile, Strategy.TOMORROW), project_root=runtime.project_root,
        )
        if tomorrow is not None:
            tomorrow_model = tomorrow.model
            identities.append({
                "profile": profile, "strategy": "tomorrow", "target": tomorrow_model.target.identity,
                "input_hash": tomorrow_model.history_snapshot_hash, "model_hash": tomorrow.identity,
            })
            values[(profile, "tomorrow")] = (
                *tomorrow_model.calibration_evidence.weights,
                ProjectLightGBMModel(tomorrow_model.lightgbm) if tomorrow_model.lightgbm is not None else
                asdict(tomorrow_model.logistic) if tomorrow_model.logistic is not None else
                asdict(tomorrow_model.tcn) if tomorrow_model.tcn is not None else None,
            )
        target = targets.for_profile(profile, Strategy.D25)
        loaded = LoadD25ScoringProfile(model_root, profile, target)
        model_hash = loaded.heads[Strategy.D25].predictor.model_hash
        d25 = ReadD25ProbabilityModel(loaded)
        publication, = loaded.publications
        if publication.probability_hash != model_hash or publication.model_hash != model_hash:
            raise ValueError("training_alignment_d25_probability_publication_mismatch")
        identities.append({
            "profile": profile, "strategy": "d25", "target": target.identity,
            "input_hash": d25.binding.input_hash, "model_hash": model_hash,
            "probability_model_hash": model_hash, "report_hash": ContentHash(d25.assessment),
        })
        values[(profile, "d25")] = (
            CanonicalValue(d25.calibration), CanonicalValue(d25.assessment),
            tuple(
                (key, ProjectLightGBMModel(model.tree) if isinstance(model, D25TreeModel) else asdict(model))
                for key, model in d25.industry_models
            ),
        )
    return identities, values


def _fingerprint_model_object(value: object) -> dict[str, object]:
    if not isinstance(value, dict):
        raise ValueError("training_alignment_model_document_invalid")
    result: dict[str, object] = {}
    for key, item in value.items():
        if not isinstance(key, str):
            raise ValueError("training_alignment_model_document_invalid")
        result[key] = item
    return result


def ProjectLightGBMModel(value: object) -> dict[str, object]:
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


def BuildModelFingerprints(
    profiles: tuple[ScoringProfileId, ...],
    event_values: dict[tuple[ScoringProfileId, str], object], *, d25_only: bool = False,
) -> tuple[dict[str, object], ...]:
    """Fingerprint the same verified generation from which publication identities were read."""
    fingerprints: list[dict[str, object]] = []
    strategies = ("d25",) if d25_only else ("tomorrow", "d25")
    for profile in profiles:
        for strategy in strategies:
            values = event_values.get((profile, strategy))
            if values is None:
                raise ValueError("training_alignment_probability_model_missing")
            numeric = json.dumps(values, ensure_ascii=True, sort_keys=True, allow_nan=False).encode()
            fingerprints.append({
                "profile": profile,
                "strategy": strategy,
                "model_values_and_metrics_sha256": hashlib.sha256(numeric).hexdigest(),
            })
    return tuple(fingerprints)
