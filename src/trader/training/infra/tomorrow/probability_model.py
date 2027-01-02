"""Profile-owned Tomorrow models and atomic publication."""

from __future__ import annotations

import json
import math
from collections.abc import Callable
from dataclasses import asdict, dataclass, field, fields
from datetime import date, datetime
from itertools import islice
from pathlib import Path
from typing import TYPE_CHECKING

import lightgbm as lgb
import numpy as np

from trader.infra.regular_file import ReadRegularFile
from trader.infra.serialization.canonical import ContentHash
from trader.recommendation.domain.market.return_probabilities import ReturnProbabilities
from trader.recommendation.domain.market.tomorrow_probability import (
    TOMORROW_FEATURE_NAMES,
    TOMORROW_SEQUENCE_FEATURE_NAMES,
)
from trader.recommendation.domain.market.v5.features import SEQUENCE_CONTRACT
from trader.recommendation.domain.outcomes.prediction_target import ParsePredictionTargetIdentity, PredictionTarget
from trader.recommendation.domain.publication.models import Strategy
from trader.recommendation.domain.scoring.profile_identity import (
    TOMORROW_PROBABILITY_SCORE_SCALE,
    ScoringProfileId,
    TomorrowScoreScale,
)
from trader.training.domain.model_publication import ModelPublicationIdentity
from trader.training.domain.model_quality import ModelQuality
from trader.training.domain.probability_calibration import ProbabilityCalibration
from trader.training.domain.tomorrow_probability import TomorrowDiagnosticAssessment, TomorrowEpochAssessment
from trader.training.domain.tra_checkpoints import MAX_TRA_CHECKPOINTS
from trader.training.infra.model_bundles.profile_publication import (
    ProfilePublicationLock,
    PublishStrategyModelFiles,
    RecoverStrategyPublication,
)
from trader.training.infra.model_bundles.shared_models import IsSharedModels, ReadSharedModel
from trader.training.infra.probability_calibration import (
    CalibratedOutcomes,
    DecodeProbabilityCalibration,
    EncodeProbabilityCalibration,
)
from trader.training.infra.tomorrow.dates import TomorrowDateWindows, TomorrowEarlyStoppingDays, TomorrowWindows
from trader.training.infra.tomorrow.settings import LoadTomorrowFitSettings, TomorrowAlgorithm, TomorrowFitSettings
from trader.training.infra.tomorrow.tree import TomorrowTreeScores
from trader.training.infra.tomorrow.v1.model import LogisticTomorrowModel, TomorrowLogisticScores
from trader.training.infra.tomorrow.v2.model import LoadTomorrowClassifier
from trader.training.infra.tomorrow.v3.model import V3_FEATURE_NAMES, LoadTomorrowRanker
from trader.training.infra.tomorrow.v5.model import LoadTomorrowNetwork, TomorrowTraModel
from trader.training.infra.tra.settings import TRA_NETWORK_CONTRACT
from trader.training.infra.tra.tensors import DecodeTraNetwork

if TYPE_CHECKING:
    from trader.training.infra.tra.network import TraNetwork

_MAX_MODEL_BYTES = 16 * 1024 * 1024
_MAX_METADATA_BYTES = 1024 * 1024
_METADATA_FIELDS = (
    "profile", "algorithm", "target", "features", "history_snapshot_hash", "training_contract_hash",
    "fitting_dates", "early_stopping_dates", "calibration_dates", "diagnostic", "fit_settings_hash",
    "source_cutoff", "trained_at", "calibration_evidence", "training_calendar",
)
_MODEL_FIELDS = ("logistic", "lightgbm", "tra", "calibration")


class TomorrowTrainingContractMismatch(ValueError):
    reason = "tomorrow_probability_training_contract_mismatch"

    def __init__(self) -> None:
        super().__init__(self.reason)


@dataclass(frozen=True, slots=True)
class TomorrowTrainingContract:
    profile: ScoringProfileId
    fit_settings_hash: str
    training_contract_hash: str
    windows: TomorrowDateWindows

    @classmethod
    def from_settings(cls, settings: TomorrowFitSettings) -> TomorrowTrainingContract:
        return cls(settings.profile, settings.fitting_identity, settings.identity, TomorrowWindows(settings))

    def check(self, metadata: dict[str, object]) -> None:
        if self.fit_settings_hash != metadata["fit_settings_hash"] or self.training_contract_hash != metadata["training_contract_hash"]:
            raise TomorrowTrainingContractMismatch()


def TomorrowFeatureNames(profile: ScoringProfileId) -> tuple[str, ...]:
    if profile == "v3":
        return V3_FEATURE_NAMES
    return TOMORROW_SEQUENCE_FEATURE_NAMES if profile == "v5" else TOMORROW_FEATURE_NAMES


@dataclass(frozen=True, slots=True)
class TomorrowProbabilityModel:
    profile: ScoringProfileId
    target: PredictionTarget
    history_snapshot_hash: str
    training_contract_hash: str
    fitting_dates: tuple[date, ...]
    calibration_dates: tuple[date, ...]
    calibration_evidence: ProbabilityCalibration
    logistic: LogisticTomorrowModel | None
    lightgbm: str | None
    tra: TomorrowTraModel | None = None
    fit_settings_hash: str = field(kw_only=True)
    early_stopping_dates: tuple[date, ...] = field(kw_only=True)
    diagnostic: TomorrowDiagnosticAssessment = field(kw_only=True)
    windows: TomorrowDateWindows = field(kw_only=True)
    training_calendar: tuple[date, ...] = field(kw_only=True)
    source_cutoff: date = field(kw_only=True)
    trained_at: datetime = field(kw_only=True)

    def __post_init__(self) -> None:
        if (
            self.target.strategy is not Strategy.TOMORROW
            or not _valid_hash(self.history_snapshot_hash) or not _valid_hash(self.training_contract_hash)
            or not _valid_hash(self.fit_settings_hash)
            or len(self.early_stopping_dates) != TomorrowEarlyStoppingDays(self.profile)
            or len(self.early_stopping_dates) != len(self.diagnostic.early_stopping_dates)
            or not _seat_counts_match_profile(self.profile, self.diagnostic)
            or (self.logistic is not None) != (self.profile == "v1")
            or (self.lightgbm is not None) != (self.profile in {"v2", "v3"})
            or (self.tra is not None) != (self.profile == "v5")
            or self.calibration_evidence.downside is None
            or self.lightgbm == ""
        ):
            raise ValueError("tomorrow_probability_artifact_invalid")
        self.windows.check_dates(
            self.training_calendar,
            self.source_cutoff,
            self.fitting_dates,
            self.early_stopping_dates,
            self.calibration_dates,
            self.diagnostic,
        )
        _quality(self.trained_at, self.source_cutoff, self.calibration_dates, self.calibration_evidence, self.diagnostic)

    @property
    def algorithm(self) -> str:
        return TomorrowAlgorithm(self.profile)


@dataclass(frozen=True, slots=True)
class LoadedTomorrowProbabilityModel:
    identity: str
    model: TomorrowProbabilityModel
    booster: lgb.Booster | None
    network: TraNetwork | None = None

    @property
    def publication(self) -> ModelPublicationIdentity:
        model = self.model
        return _publication_identity(
            model.profile, self.identity, model.history_snapshot_hash,
            _quality(model.trained_at, model.source_cutoff, model.calibration_dates,
                     model.calibration_evidence, model.diagnostic),
        )

    def predict_probability(self, features: tuple[float, ...]) -> float:
        probability = self.predict_probabilities((features,))[0]
        if probability is None:
            raise ValueError("tomorrow_prediction_invalid")
        return probability.target_probability

    def predict_probabilities(self, rows: tuple[tuple[float, ...], ...]) -> tuple[ReturnProbabilities | None, ...]:
        if not rows:
            return ()
        width = len(TomorrowFeatureNames(self.model.profile))
        required = len(TOMORROW_FEATURE_NAMES) if self.model.profile == "v3" else width
        if any(
            len(features) != width or not all(math.isfinite(value) for value in features[:required])
            or any(math.isinf(value) for value in features[required:])
            for features in rows
        ):
            raise ValueError("tomorrow_prediction_features_invalid")
        matrix = np.asarray(rows, dtype=np.float64)
        coefficients = self.model.logistic
        if coefficients is not None:
            scores = TomorrowLogisticScores(coefficients, matrix)
        elif self.network is not None:
            transforms = self.model.tra
            assert transforms is not None
            means, scales = np.asarray(transforms.means), np.asarray(transforms.scales)
            scores = self.network.predict((matrix - means) / scales)
        else:
            assert self.booster is not None
            scores = TomorrowTreeScores(self.booster, matrix)
        expected = (len(rows),) if self.model.profile == "v3" else (len(rows), 3)
        if scores.shape != expected:
            raise ValueError("tomorrow_prediction_invalid")
        finite = np.isfinite(scores).reshape(len(rows), -1).all(axis=1)
        if self.model.profile != "v1" and not finite.all():
            raise ValueError("tomorrow_prediction_invalid")
        probabilities: list[ReturnProbabilities | None] = [None] * len(rows)
        if finite.any():
            values = CalibratedOutcomes(scores[finite], self.model.calibration_evidence)
            for index, (loss, neutral, hit) in zip(np.flatnonzero(finite), values, strict=True):
                probabilities[index] = ReturnProbabilities(float(loss), float(neutral), float(hit))
        return tuple(probabilities)


def _calibration_weights(calibration: ProbabilityCalibration) -> tuple[float, ...]:
    if calibration.downside is None:
        raise ValueError("tomorrow_three_class_calibration_required")
    return (*calibration.weights, *calibration.downside.weights)


def _document(model: TomorrowProbabilityModel) -> dict[str, object]:
    logistic = model.logistic
    tra = model.tra
    diagnostic = model.diagnostic
    return {
        "profile": model.profile,
        "algorithm": model.algorithm,
        "target": model.target.identity,
        "features": TomorrowFeatureNames(model.profile),
        "history_snapshot_hash": model.history_snapshot_hash,
        "trained_at": model.trained_at.isoformat(),
        "source_cutoff": model.source_cutoff.isoformat(),
        "training_calendar": tuple(day.isoformat() for day in model.training_calendar),
        "calibration_evidence": EncodeProbabilityCalibration(model.calibration_evidence),
        "training_contract_hash": model.training_contract_hash,
        "fit_settings_hash": model.fit_settings_hash,
        "fitting_dates": tuple(day.isoformat() for day in model.fitting_dates),
        "early_stopping_dates": tuple(day.isoformat() for day in model.early_stopping_dates),
        "calibration_dates": tuple(day.isoformat() for day in model.calibration_dates),
        "diagnostic": {
            "model_identity": diagnostic.model_identity,
            "fitting_dates": tuple(day.isoformat() for day in diagnostic.fitting_dates),
            "early_stopping_dates": tuple(day.isoformat() for day in diagnostic.early_stopping_dates),
            "calibration_dates": tuple(day.isoformat() for day in diagnostic.calibration_dates),
            "assessment_dates": tuple(day.isoformat() for day in diagnostic.assessment_dates),
            "rows": diagnostic.rows, "positive_rows": diagnostic.positive_rows, "brier": diagnostic.brier,
            "hits": diagnostic.hits, "seats": diagnostic.seats, "unsettled": diagnostic.unsettled,
            "calibration_evidence": EncodeProbabilityCalibration(diagnostic.calibration_evidence),
            "baseline_brier": diagnostic.baseline_brier,
            "downside_brier": diagnostic.downside_brier,
            "neutral_brier": diagnostic.neutral_brier,
            "log_loss": diagnostic.log_loss,
            "checkpoints": tuple(asdict(item) for item in diagnostic.checkpoints),
        },
        "logistic": None if logistic is None else {
            "intercept": logistic.intercept, "weights": logistic.weights,
            "means": logistic.means, "scales": logistic.scales,
        },
        "lightgbm": model.lightgbm,
        "tra": None if tra is None else {
            "means": tra.means, "scales": tra.scales,
            "network": {
                "contract": SEQUENCE_CONTRACT, "architecture": TRA_NETWORK_CONTRACT,
                "hidden_channels": tra.architecture.hidden_channels, "compute_dtype": tra.architecture.compute_dtype,
                "experts": tra.architecture.experts,
                "dropout": tra.dropout, "weights": tuple(asdict(tensor) for tensor in tra.tensors),
            },
        },
        "calibration": _calibration_weights(model.calibration_evidence),
    }


def TomorrowProbabilityModelPath(model_root: Path, profile: ScoringProfileId) -> Path:
    return model_root / profile / Strategy.TOMORROW.value / "model.json"


def PublishTomorrowProbabilityModel(model_root: Path, model: TomorrowProbabilityModel) -> str:
    document = _document(model)
    identity = ContentHash(document)
    model_text = json.dumps({key: document[key] for key in _MODEL_FIELDS}, ensure_ascii=True, allow_nan=False)
    metadata = {"identity": identity, **{key: document[key] for key in _METADATA_FIELDS}}
    metadata_text = json.dumps(metadata, ensure_ascii=True, allow_nan=False)
    if len(model_text) > _MAX_MODEL_BYTES or len(metadata_text) > _MAX_METADATA_BYTES:
        raise ValueError("tomorrow_probability_artifact_too_large")
    if model.lightgbm is not None:
        _load_tree(model.lightgbm, model.profile)
    if model.tra is not None:
        _decode_tra(json.loads(model_text)["tra"])
    PublishStrategyModelFiles(model_root / model.profile, Strategy.TOMORROW, model_text, metadata_text)
    return identity


def LoadTomorrowProbabilityModel(
    model_root: Path, profile: ScoringProfileId, target: PredictionTarget, *, project_root: Path,
) -> LoadedTomorrowProbabilityModel | None:
    if target.strategy is not Strategy.TOMORROW:
        raise ValueError("tomorrow_probability_target_invalid")
    pair = _read_documents(model_root, profile, include_model=True)
    if pair is None:
        return None
    model_text, metadata_text = pair
    assert model_text is not None
    return _decode_model(model_text, metadata_text, profile, project_root, target)


def CaptureTomorrowPublication(
    model_root: Path, profile: ScoringProfileId, target: PredictionTarget, expected_identity: str, *, project_root: Path,
) -> tuple[bytes, bytes, datetime]:
    """Reopen the training receipt and return only the exactly verified generation."""
    pair = _read_documents(model_root, profile, include_model=True)
    if pair is None or pair[0] is None:
        raise FileNotFoundError("tomorrow_share_publication_missing")
    loaded = _decode_model(pair[0], pair[1], profile, project_root, target)
    if loaded is None or loaded.identity != expected_identity:
        raise ValueError("tomorrow_share_publication_changed")
    return pair[0], pair[1], loaded.model.trained_at


def _decode_model(
    model_text: bytes,
    metadata_text: bytes,
    profile: ScoringProfileId,
    project_root: Path,
    target: PredictionTarget | None,
) -> LoadedTomorrowProbabilityModel | None:
    """Validate one captured generation without reacquiring the publication lock."""
    metadata, identity, published_target, diagnostic = _parse_metadata(metadata_text, profile)
    source = _verified_document(model_text, metadata, identity)
    if target is not None and target != published_target:
        return None
    settings = LoadTomorrowFitSettings(project_root, profile)
    contract = TomorrowTrainingContract.from_settings(settings)
    contract.check(metadata)
    training_identity = source["training_contract_hash"]
    snapshot = source["history_snapshot_hash"]
    tree = source["lightgbm"]
    linear = source["logistic"]
    calibration = _numbers(source["calibration"])
    evidence = DecodeProbabilityCalibration(source["calibration_evidence"])
    if (
        not isinstance(snapshot, str) or not isinstance(training_identity, str)
        or (tree is not None and not isinstance(tree, str)) or calibration != _calibration_weights(evidence)
        or (linear is not None and (not isinstance(linear, dict) or set(linear) != {"intercept", "weights", "means", "scales"}))
    ):
        raise ValueError("tomorrow_probability_artifact_invalid")
    model = TomorrowProbabilityModel(
        profile, published_target, snapshot, training_identity, _dates(source["fitting_dates"]), _dates(source["calibration_dates"]),
        evidence,
        logistic=None if linear is None else LogisticTomorrowModel(
            _numbers(linear["intercept"]), _matrix(linear["weights"]), _numbers(linear["means"]), _numbers(linear["scales"]),
        ),
        lightgbm=tree,
        tra=None if source["tra"] is None else _decode_tra(source["tra"]),
        fit_settings_hash=contract.fit_settings_hash,
        early_stopping_dates=_dates(source["early_stopping_dates"]), diagnostic=diagnostic,
        windows=contract.windows, training_calendar=_dates(source["training_calendar"]),
        trained_at=_trained_at(source["trained_at"]), source_cutoff=_source_cutoff(source["source_cutoff"]),
    )
    return LoadedTomorrowProbabilityModel(
        identity, model, None if tree is None else _load_tree(tree, profile),
        None if model.tra is None else LoadTomorrowNetwork(model.tra),
    )


def _verified_document(model_text: bytes, metadata: dict[str, object], identity: str) -> dict[str, object]:
    model: object = json.loads(model_text)
    if not isinstance(model, dict) or set(model) != set(_MODEL_FIELDS):
        raise ValueError("tomorrow_probability_artifact_invalid")
    source = {**model, **{key: metadata[key] for key in _METADATA_FIELDS}}
    if ContentHash(source) != identity:
        raise ValueError("tomorrow_probability_artifact_contract_mismatch")
    return source


def RecoverTomorrowProbabilityModel(model_root: Path, profile: ScoringProfileId, *, project_root: Path) -> None:
    """Restore only a fully decodable prior model, retaining its original prediction target."""
    def validate(directory: Path) -> None:
        _decode_model(
            ReadRegularFile(directory / "model.json", maximum_bytes=_MAX_MODEL_BYTES),
            ReadRegularFile(directory / "metadata.json", maximum_bytes=_MAX_METADATA_BYTES),
            profile,
            project_root,
            None,
        )

    RecoverStrategyPublication(model_root / profile, Strategy.TOMORROW, validate)


def ReadTomorrowPublicationIdentity(
    model_root: Path, contract: TomorrowTrainingContract, target: PredictionTarget, *, cancel_requested: Callable[[], bool],
) -> ModelPublicationIdentity | None:
    profile = contract.profile
    pair = _read_documents(model_root, profile, include_model=False, cancel_requested=cancel_requested)
    if pair is None:
        return None
    metadata, identity, published_target, diagnostic = _parse_metadata(pair[1], profile)
    if target != published_target:
        return None
    contract.check(metadata)
    snapshot = metadata["history_snapshot_hash"]
    dates = _dates(metadata["calibration_dates"])
    if not isinstance(snapshot, str) or not _valid_hash(snapshot):
        raise ValueError("tomorrow_probability_artifact_invalid")
    source_cutoff = _source_cutoff(metadata["source_cutoff"])
    contract.windows.check_dates(
        _dates(metadata["training_calendar"]),
        source_cutoff,
        _dates(metadata["fitting_dates"]),
        _dates(metadata["early_stopping_dates"]),
        dates,
        diagnostic,
    )
    quality = _quality(
        _trained_at(metadata["trained_at"]), source_cutoff, dates,
        DecodeProbabilityCalibration(metadata["calibration_evidence"]), diagnostic,
    )
    return _publication_identity(profile, identity, snapshot, quality)


def _quality(
    trained_at: datetime, source_cutoff: date, dates: tuple[date, ...],
    calibration: ProbabilityCalibration, diagnostic: TomorrowDiagnosticAssessment,
) -> ModelQuality:
    return ModelQuality(
        trained_at, source_cutoff, dates[-1], calibration, diagnostic.assessment_dates[0], diagnostic.assessment_dates[-1],
        diagnostic.rows, diagnostic.brier, diagnostic.baseline_brier, True, diagnostic.calibration_evidence,
        diagnostic.hits, diagnostic.seats, diagnostic.unsettled,
    )


def _publication_identity(
    profile: ScoringProfileId, identity: str, history_snapshot_hash: str, quality: ModelQuality,
) -> ModelPublicationIdentity:
    return ModelPublicationIdentity(
        profile, Strategy.TOMORROW, identity, identity, quality.label_cutoff, history_snapshot_hash, identity,
        probability_hash=identity, quality=quality,
    )


def _seat_counts_match_profile(profile: ScoringProfileId, diagnostic: TomorrowDiagnosticAssessment) -> bool:
    return (
        (diagnostic.seats is not None) == (TomorrowScoreScale(profile) == TOMORROW_PROBABILITY_SCORE_SCALE)
        and bool(diagnostic.checkpoints) == (profile == "v5")
    )


def _parse_metadata(
    encoded: bytes, profile: ScoringProfileId,
) -> tuple[dict[str, object], str, PredictionTarget, TomorrowDiagnosticAssessment]:
    metadata: object = json.loads(encoded)
    if not isinstance(metadata, dict) or set(metadata) != {"identity", *_METADATA_FIELDS}:
        raise ValueError("tomorrow_probability_artifact_invalid")
    identity: object = metadata["identity"]
    target_identity: object = metadata["target"]
    target = ParsePredictionTargetIdentity(target_identity) if isinstance(target_identity, str) else None
    if (
        not isinstance(identity, str) or not _valid_hash(identity)
        or metadata["profile"] != profile or metadata["algorithm"] != TomorrowAlgorithm(profile)
        or metadata["features"] != list(TomorrowFeatureNames(profile))
        or target is None or target.strategy is not Strategy.TOMORROW or target.identity != target_identity
    ):
        raise ValueError("tomorrow_probability_artifact_contract_mismatch")
    diagnostic = metadata["diagnostic"]
    early = TomorrowEarlyStoppingDays(profile)
    if (
        not isinstance(diagnostic, dict) or len(_dates(metadata["early_stopping_dates"])) != early
        or len(_dates(diagnostic.get("early_stopping_dates"))) != early
    ):
        raise ValueError("tomorrow_probability_artifact_date_windows_invalid")
    assessment = _diagnostic(diagnostic)
    if (
        not _seat_counts_match_profile(profile, assessment)
        or DecodeProbabilityCalibration(metadata["calibration_evidence"]).downside is None
    ):
        raise ValueError("tomorrow_probability_artifact_invalid")
    return dict(metadata), identity, target, assessment


def _read_documents(
    model_root: Path,
    profile: ScoringProfileId,
    *,
    include_model: bool,
    cancel_requested: Callable[[], bool] | None = None,
) -> tuple[bytes | None, bytes] | None:
    if IsSharedModels(model_root):
        return ReadSharedModel(
            model_root, profile, Strategy.TOMORROW, include_model=include_model, cancel_requested=cancel_requested,
        )
    profile_root = model_root / profile
    if not profile_root.exists() and not profile_root.is_symlink():
        return None
    model_path = TomorrowProbabilityModelPath(model_root, profile)
    head_root = model_path.parent
    timeout = 2.0 if include_model else 1.0
    with ProfilePublicationLock(profile_root, timeout, cancel_requested=cancel_requested):
        if profile_root.is_symlink() or head_root.is_symlink():
            raise ValueError("tomorrow_probability_artifact_invalid")
        try:
            if {path.name for path in islice(head_root.iterdir(), 3)} - {"model.json", "metadata.json"}:
                raise ValueError("tomorrow_probability_artifact_invalid")
            if model_path.is_symlink() or not model_path.is_file():
                raise FileNotFoundError(model_path)
            model = ReadRegularFile(model_path, maximum_bytes=_MAX_MODEL_BYTES) if include_model else None
            metadata = ReadRegularFile(head_root / "metadata.json", maximum_bytes=_MAX_METADATA_BYTES)
        except FileNotFoundError:
            return None
    return model, metadata


def _load_tree(tree: str, profile: ScoringProfileId) -> lgb.Booster:
    return LoadTomorrowRanker(tree) if profile == "v3" else LoadTomorrowClassifier(tree)


def _decode_tra(value: object) -> TomorrowTraModel:
    if not isinstance(value, dict) or set(value) != {"means", "scales", "network"}:
        raise ValueError("tomorrow_probability_tra_payload_invalid")
    dropout, tensors, architecture = DecodeTraNetwork(value["network"], len(TOMORROW_FEATURE_NAMES))
    return TomorrowTraModel(_numbers(value["means"]), _numbers(value["scales"]), dropout, tensors, architecture)


def _valid_hash(value: str) -> bool:
    return len(value) == 64 and all(character in "0123456789abcdef" for character in value)


def _number(value: object) -> float:
    if type(value) not in {int, float}:
        raise ValueError("tomorrow_probability_artifact_invalid")
    assert isinstance(value, (int, float))
    try:
        result = float(value)
    except OverflowError as exc:
        raise ValueError("tomorrow_probability_artifact_invalid") from exc
    if not math.isfinite(result):
        raise ValueError("tomorrow_probability_artifact_invalid")
    return result


def _numbers(values: object) -> tuple[float, ...]:
    if not isinstance(values, list):
        raise ValueError("tomorrow_probability_artifact_invalid")
    return tuple(_number(value) for value in values)


def _matrix(values: object) -> tuple[tuple[float, ...], ...]:
    if not isinstance(values, list):
        raise ValueError("tomorrow_probability_artifact_invalid")
    return tuple(_numbers(row) for row in values)


def _dates(values: object) -> tuple[date, ...]:
    if not isinstance(values, list) or any(not isinstance(value, str) for value in values):
        raise ValueError("tomorrow_probability_artifact_invalid")
    return tuple(date.fromisoformat(value) for value in values)


def _source_cutoff(value: object) -> date:
    if not isinstance(value, str):
        raise ValueError("tomorrow_probability_source_cutoff_invalid")
    return date.fromisoformat(value)


def _trained_at(value: object) -> datetime:
    if not isinstance(value, str):
        raise ValueError("tomorrow_probability_trained_at_invalid")
    trained_at = datetime.fromisoformat(value)
    if trained_at.utcoffset() is None:
        raise ValueError("tomorrow_probability_trained_at_invalid")
    return trained_at


def DecodeTomorrowCheckpoints(value: object) -> tuple[TomorrowEpochAssessment, ...]:
    if not isinstance(value, list) or len(value) > MAX_TRA_CHECKPOINTS:
        raise ValueError("tomorrow_epoch_assessment_invalid")
    required = {item.name for item in fields(TomorrowEpochAssessment)}
    checkpoints = []
    for row in value:
        if not isinstance(row, dict) or set(row) != required:
            raise ValueError("tomorrow_epoch_assessment_invalid")
        checkpoints.append(TomorrowEpochAssessment(
            row["epoch"], _number(row["downside_brier"]), _number(row["neutral_brier"]),
            _number(row["brier"]), _number(row["log_loss"]), row["hits"], row["seats"], row["unsettled"],
            None if row["mean_return"] is None else _number(row["mean_return"]),
        ))
    return tuple(checkpoints)


def _diagnostic(value: object) -> TomorrowDiagnosticAssessment:
    if (
        not isinstance(value, dict) or set(value) != {item.name for item in fields(TomorrowDiagnosticAssessment)}
        or not isinstance(value["model_identity"], str)
    ):
        raise ValueError("tomorrow_diagnostic_assessment_invalid")
    return TomorrowDiagnosticAssessment(
        value["model_identity"], _dates(value["fitting_dates"]), _dates(value["early_stopping_dates"]),
        _dates(value["calibration_dates"]), _dates(value["assessment_dates"]), value["rows"], value["positive_rows"],
        _number(value["brier"]), value["hits"], value["seats"], value["unsettled"],
        DecodeProbabilityCalibration(value["calibration_evidence"]), _number(value["baseline_brier"]),
        _number(value["downside_brier"]), _number(value["neutral_brier"]), _number(value["log_loss"]),
        DecodeTomorrowCheckpoints(value["checkpoints"]),
    )


__all__ = [
    "CaptureTomorrowPublication",
    "DecodeTomorrowCheckpoints",
    "LoadedTomorrowProbabilityModel",
    "LoadTomorrowProbabilityModel",
    "RecoverTomorrowProbabilityModel",
    "ReadTomorrowPublicationIdentity",
    "PublishTomorrowProbabilityModel",
    "TomorrowProbabilityModel",
    "TomorrowProbabilityModelPath",
    "TomorrowTrainingContractMismatch",
    "TomorrowTrainingContract",
    "TomorrowFeatureNames",
]
