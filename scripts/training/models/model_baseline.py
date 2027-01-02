"""Inspect isolated probability model pairs with the production loaders, without fitting."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
from dataclasses import dataclass
from datetime import date
from itertools import islice
from pathlib import Path
from tempfile import TemporaryDirectory

from scripts.core.paths import PROJECT_ROOT, ExternalPath
from scripts.core.reporting import EmitReport
from trader.infra.clock.shanghai import ShanghaiClock
from trader.infra.clock.utc import UtcNow
from trader.infra.disk_probe import DiskProbe
from trader.infra.regular_file import ReadRegularFile
from trader.infra.serialization.canonical import ContentHash
from trader.infra.settings import LoadRuntimeSettings
from trader.recommendation.application.ports.loaded_profile import ModelInput, ModelPredictorPort
from trader.recommendation.domain.market.return_probabilities import ReturnProbabilities
from trader.recommendation.domain.market.v5.features import ModelPriceVolumeSequence
from trader.recommendation.domain.outcomes.prediction_target import ParsePredictionTargetIdentity, PredictionTarget
from trader.recommendation.domain.publication.models import Strategy
from trader.recommendation.domain.scoring.profile_identity import SCORING_PROFILE_IDS, ScoringProfileId
from trader.recommendation.infra.settings.loading import LoadPredictionTargets
from trader.training.application.resources import TrainingProfileThreads
from trader.training.domain.model_publication import ModelPublicationIdentity
from trader.training.infra.resource_settings import LoadTrainingResourceSettings


@dataclass(frozen=True, slots=True)
class _Prediction:
    input_hash: str
    probabilities: ReturnProbabilities
    rank_raw: float | None = None


@dataclass(frozen=True, slots=True)
class _LoadedHead:
    publication: ModelPublicationIdentity
    predictor_hash: str
    features: tuple[str, ...]
    fitting_dates: tuple[date, ...]
    contract_hash: str
    prediction: _Prediction | None = None


def _probe_values(width: int) -> tuple[float, ...]:
    return tuple(((i % 23) - 11) / 128 for i in range(width))


def _probe_d25(predictor: ModelPredictorPort, width: int, calendar: tuple[date, ...]) -> _Prediction:
    values = _probe_values(width)
    code = "000001"
    alpha = values[:len(predictor.feature_ids)]
    sequence = None
    if predictor.profile_id == "v5":
        sequence = ModelPriceVolumeSequence(code, calendar[-61:], values[len(alpha):], "synthetic")
    industry = "synthetic" if predictor.profile_id in ("v1", "v3") else min(predictor.industry_ids)
    item = ModelInput(code, alpha, industry, sequence)
    prediction, = predictor.predict((item,))
    if (
        prediction.code != code or prediction.downside_probability is None
        or prediction.neutral_probability is None or prediction.target_probability is None
        or predictor.profile_id == "v3" and not prediction.has_valid_rank
    ):
        raise ValueError("invalid_d25_probe")
    return _Prediction(
        ContentHash(item), ReturnProbabilities(
            prediction.downside_probability, prediction.neutral_probability, prediction.target_probability,
        ), prediction.rank_raw,
    )


def _d25_contract(profile: ScoringProfileId, threads: TrainingProfileThreads) -> str:
    """D25 load accepts an internally consistent historical fit. Check current settings separately."""
    if profile == "v1":
        from trader.training.domain.v1.learned_rank import LEARNED_RANK_CONTRACT
        from trader.training.infra.learned_rank_settings import LoadV1TrainingSettings

        return ContentHash((LEARNED_RANK_CONTRACT, LoadV1TrainingSettings(PROJECT_ROOT)))

    from trader.training.infra.d25.contracts import StandardD25Profile
    from trader.training.infra.tra.settings import TraFittingParameters
    from trader.training.infra.training_contract import BuildTrainingContractHash
    from trader.training.infra.training_settings import LoadD25TrainingSettings

    settings = LoadD25TrainingSettings(PROJECT_ROOT, profile)
    lane = StandardD25Profile(profile, history_sessions=settings.history_sessions)
    settings.require_profile(lane)
    count = (
        settings.fitting.compute_threads if isinstance(settings.fitting, TraFittingParameters)
        else threads.for_profile(profile)
    )
    return BuildTrainingContractHash(lane, lane.head_for_strategy(Strategy.D25), settings, compute_threads=count)


def _load_head(root: Path, profile: ScoringProfileId, target: PredictionTarget, probe: bool) -> _LoadedHead:
    if target.strategy is Strategy.TOMORROW:
        from trader.training.infra.tomorrow.probability_model import LoadTomorrowProbabilityModel, TomorrowFeatureNames

        tomorrow = LoadTomorrowProbabilityModel(root, profile, target, project_root=PROJECT_ROOT)
        if tomorrow is None:
            raise ValueError("tomorrow_model_unavailable")
        features = TomorrowFeatureNames(profile)
        prediction = None
        if probe:
            values = _probe_values(len(features))
            result, = tomorrow.predict_probabilities((values,))
            if result is None:
                raise ValueError("invalid_tomorrow_probe")
            prediction = _Prediction(ContentHash(values), result)
        return _LoadedHead(
            tomorrow.publication, tomorrow.identity, features, tomorrow.model.fitting_dates,
            tomorrow.model.training_contract_hash, prediction,
        )

    from trader.training.infra.d25.probability_model import LoadD25ScoringProfile, ReadD25ProbabilityModel

    loaded = LoadD25ScoringProfile(root, profile, target)
    publication, = loaded.publications
    model = ReadD25ProbabilityModel(loaded)
    predictor = loaded.heads[Strategy.D25].predictor
    return _LoadedHead(
        publication, predictor.model_hash, model.features, model.fitting_dates, model.binding.training_contract_hash,
        _probe_d25(predictor, len(model.features), model.binding.training_calendar) if probe else None,
    )


def _identity_error(metadata: bytes, profile: ScoringProfileId, target: PredictionTarget) -> str | None:
    """Classify misplaced pairs before the loaders reject their strategy-specific schemas."""
    document: object = json.loads(metadata)
    if not isinstance(document, dict) or not isinstance(document.get("target"), str):
        return "invalid_metadata"
    actual = ParsePredictionTargetIdentity(document["target"])
    if actual is None or document.get("profile") not in SCORING_PROFILE_IDS:
        return "invalid_metadata"
    if document["profile"] != profile:
        return "profile_mismatch"
    if actual.strategy is not target.strategy:
        return "strategy_mismatch"
    return "target_mismatch" if actual != target else None


def _project_evidence(head: _LoadedHead, profile: ScoringProfileId, target: PredictionTarget) -> dict[str, object]:
    publication = head.publication
    quality = publication.quality
    if (
        publication.profile_id != profile or publication.strategy is not target.strategy
        or publication.model_hash != head.predictor_hash or publication.probability_hash != head.predictor_hash
        or quality is None or not head.fitting_dates
    ):
        raise ValueError("model_publication_mismatch")
    return {
        "model_hash": publication.model_hash, "metadata_hash": publication.metadata_hash,
        "training_contract_hash": head.contract_hash, "training_run_hash": publication.training_run_hash,
        "training_history_hash": publication.training_history_hash,
        "feature_count": len(head.features), "ordered_features_hash": ContentHash(head.features),
        "trained_at": quality.trained_at.isoformat(), "source_cutoff": quality.source_cutoff.isoformat(),
        "label_cutoff": quality.label_cutoff.isoformat(), "fitting_sessions": len(head.fitting_dates),
        "fitting_start": head.fitting_dates[0].isoformat(), "fitting_end": head.fitting_dates[-1].isoformat(),
        "validation": {
            "start": quality.validation_start.isoformat(), "end": quality.validation_end.isoformat(),
            "calibration": quality.calibration.method, "coverage_complete": quality.coverage_complete,
            "scored_rows": quality.scored_rows, "brier": quality.brier, "baseline_brier": quality.baseline_brier,
            "hits": quality.hits, "seats": quality.seats, "unsettled": quality.unsettled,
        },
    }


def InspectModelPair(
    root: Path, profile: ScoringProfileId, target: PredictionTarget, threads: TrainingProfileThreads,
    *, probe: bool = False,
) -> dict[str, object]:
    """Read only the expected files. Publication recovery and lock writes stay in scratch."""
    if profile not in SCORING_PROFILE_IDS:
        raise ValueError("invalid_scoring_profile")
    relative = Path(profile) / target.strategy.value
    source = root / relative
    row: dict[str, object] = {
        "profile": profile, "strategy": target.strategy.value, "target": target.identity, "status": "rejected",
    }
    try:
        if source.parent.is_symlink() or source.is_symlink():
            return {**row, "reason": "invalid_directory"}
        if not source.is_dir():
            return {**row, "reason": "missing_pair"}
        names = {path.name for path in islice(source.iterdir(), 3)}
        if names - {"model.json", "metadata.json"}:
            return {**row, "reason": "unexpected_file"}
        if "metadata.json" not in names:
            return {**row, "reason": "missing_metadata"}
        if "model.json" not in names:
            return {**row, "reason": "missing_model"}
        metadata = ReadRegularFile(source / "metadata.json", maximum_bytes=32 * 1024**2)
        error = _identity_error(metadata, profile, target)
        if error:
            return {**row, "reason": error}
        model = ReadRegularFile(source / "model.json", maximum_bytes=160 * 1024**2)
        row.update(
            metadata_sha256=hashlib.sha256(metadata).hexdigest(),
            model_sha256=hashlib.sha256(model).hexdigest(),
        )
        with TemporaryDirectory(prefix="trader-model-baseline-") as temporary:
            directory = Path(temporary) / relative
            directory.mkdir(parents=True)
            (directory / "metadata.json").write_bytes(metadata)
            (directory / "model.json").write_bytes(model)
            head = _load_head(Path(temporary), profile, target, probe)
        row.update(_project_evidence(head, profile, target))
        if target.strategy is Strategy.D25:
            expected = _d25_contract(profile, threads)
            if expected != head.contract_hash:
                return {**row, "reason": "training_contract_mismatch", "expected_training_contract_hash": expected}
        if head.prediction is not None:
            probabilities = head.prediction.probabilities
            row["quality_hash"] = ContentHash(head.publication.quality)
            row["probe"] = {
                "synthetic_input_hash": head.prediction.input_hash, "threshold_bps": target.threshold_bps,
                "downside_probability": probabilities.downside_probability,
                "neutral_probability": probabilities.neutral_probability,
                "target_probability": probabilities.target_probability, "rank_raw": head.prediction.rank_raw,
            }
        return {**row, "status": "loaded"}
    except ImportError:
        return {**row, "reason": "missing_runtime_dependency"}
    except OSError:
        return {**row, "reason": "artifact_io_error"}
    except (ValueError, OverflowError, RecursionError):
        return {**row, "reason": "invalid_artifact"}


def Main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    combinations = tuple((profile, strategy) for profile in SCORING_PROFILE_IDS
                         for strategy in (Strategy.TOMORROW, Strategy.D25))
    parser.add_argument("--pair", action="append", choices=[f"{p}/{s.value}" for p, s in combinations],
                        help="Probe only these profile/strategy pairs. Repeatable, default all eight.")
    parser.add_argument("--model-root", type=Path, required=True, help="Absolute isolated copy containing v1/v2/v3/v5")
    parser.add_argument("--probe", action="store_true", help="Run a deterministic synthetic input through each predictor")
    args = parser.parse_args()
    if args.pair and len(args.pair) != len(set(args.pair)):
        parser.error("duplicate model pair")
    runtime = LoadRuntimeSettings(PROJECT_ROOT / "config/runtime.json", offline=True)
    try:
        root = ExternalPath(args.model_root, "--model-root")
    except ValueError as exc:
        parser.error(str(exc))
    if root is None or not root.is_dir() or root.is_relative_to(runtime.data_paths.root.resolve()):
        parser.error("--model-root requires an isolated directory outside active data")
    targets = LoadPredictionTargets(runtime.strategy_config_path)
    medium = runtime.disk_medium or DiskProbe().inspect(runtime.data_paths.root).kind
    resources = LoadTrainingResourceSettings(runtime.project_root, medium)
    rows = [
        InspectModelPair(root, profile, targets.for_profile(profile, strategy), resources.cpu.profile_threads, probe=args.probe)
        for profile, strategy in combinations if not args.pair or f"{profile}/{strategy.value}" in args.pair
    ]
    loaded = sum(row["status"] == "loaded" for row in rows)
    passed = loaded == len(rows)
    summary: dict[str, object] = {
        "expected": len(rows), "loaded": loaded, "quality_acceptance": "not_evaluated", "heads": rows,
    }
    if args.probe:
        summary.update(worker_pid=os.getpid(), probe_finished_at=ShanghaiClock(UtcNow).now().isoformat())
    EmitReport({"status": "passed" if passed else "failed", "summary": summary})
    return 0 if passed else 1
