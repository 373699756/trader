"""Fit evidence, publication and inference for one D25 target probability model."""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import asdict, dataclass, field, fields
from datetime import date, datetime, timedelta
from importlib.util import find_spec
from pathlib import Path
from types import MappingProxyType

import numpy as np

from trader.download.domain.current_industry import CurrentIndustrySnapshot
from trader.infra.serialization.canonical import ContentHash
from trader.infra.serialization.fields import IsSha256Text
from trader.recommendation.application.ports.loaded_profile import (
    HeadRuntime,
    LoadedScoringProfile,
    ModelInput,
    ModelPrediction,
    ProfileEvidence,
)
from trader.recommendation.domain.market.feature_contracts import MatchV2D25Features
from trader.recommendation.domain.market.v1.features import LEARNED_RANK_FEATURE_IDS
from trader.recommendation.domain.outcomes.prediction_target import ParsePredictionTargetIdentity, PredictionTarget
from trader.recommendation.domain.publication.models import Strategy
from trader.recommendation.domain.scoring.profile_identity import D25_MODEL_IDS, ParseScoringProfile, ScoringProfileId
from trader.recommendation.domain.scoring.residualization import TRAINED_HEAD_EXPOSURE_CONTRACT, ExposureContract
from trader.training.domain.d25_assessment import D25Checkpoint, D25ProbabilityAssessment, D25ProbabilityReceipt
from trader.training.domain.model_publication import D25_PROBABILITY_TARGET_MISMATCH, ModelPublicationIdentity
from trader.training.domain.model_quality import ModelQuality
from trader.training.domain.probability_calibration import ProbabilityCalibration
from trader.training.domain.production_diagnostic_dates import V2EvaluationWindow
from trader.training.domain.profile_training import BuildProfileDiagnosticPlan, ProfileTrainingRunId
from trader.training.domain.tra_checkpoints import MAX_TRA_CHECKPOINTS
from trader.training.domain.training_dates import MAX_PRODUCTION_FIT_DATES
from trader.training.domain.training_input_identity import BuildTrainingInputHash
from trader.training.domain.v1.learned_rank import LEARNED_RANK_CONTRACT, BuildLearnedRankDateSplit, V1TrainingSettings
from trader.training.infra.d25.contracts import StandardD25Profile
from trader.training.infra.d25.model_document import D25ModelDocuments, EncodeD25ModelDocuments, ReadD25ModelDocuments
from trader.training.infra.d25.model_fields import ParseD25ModelFields, ParseD25ModelNumber
from trader.training.infra.d25.tree import D25TreeModel
from trader.training.infra.d25.v1.model import ALGORITHM as V1_ALGORITHM
from trader.training.infra.d25.v1.model import D25LogisticModel, DecodeD25Logistic, LoadD25LogisticScorer
from trader.training.infra.d25.v2.probability import ALGORITHM as V2_ALGORITHM
from trader.training.infra.d25.v2.probability import DecodeD25Classifier, LoadD25ClassifierScorer
from trader.training.infra.d25.v3.probability import ALGORITHM as V3_ALGORITHM
from trader.training.infra.d25.v3.probability import DecodeD25Ranker, LoadD25RankerScorer
from trader.training.infra.d25.v5.probability import ALGORITHM as V5_ALGORITHM
from trader.training.infra.d25.v5.probability import D25TraModel, DecodeD25Tra, EncodeD25Tra, LoadD25TraScorer
from trader.training.infra.implementation_identity import LaneTrainingImplementationIdentity
from trader.training.infra.fitting_settings import V2_WINDOW_FIELDS, ParseV2Window
from trader.training.infra.learned_rank_settings import ParseV1TrainingSettings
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
from trader.training.infra.tra.manifest import SEQUENCE_FEATURE_IDS
from trader.training.infra.training_industry_metadata import (
    ParseTrainingIndustrySnapshot,
    ProjectTrainingIndustrySnapshot,
)

_ALGORITHMS = {"v1": V1_ALGORITHM, "v2": V2_ALGORITHM, "v3": V3_ALGORITHM, "v5": V5_ALGORITHM}
_KEYS = {
    "profile", "algorithm", "target", "features", "input_hash", "training_contract_hash", "training_run_hash",
    "source_cutoff", "label_cutoff", "price_snapshot_hash", "industry_content_hash", "industry_snapshot",
    "implementation_hash", "fitting_dates", "calibration_dates", "calibration", "assessment", "trained_at",
    "training_calendar", "date_settings",
}

D25Model = D25TreeModel | D25LogisticModel | D25TraModel


class D25ProbabilityModelMissingError(FileNotFoundError):
    """No D25 model has been published at the requested location."""


class D25ProbabilityModelInvalidError(ValueError):
    """The published generation cannot be used for the requested D25 target."""


@dataclass(frozen=True, slots=True)
class D25ProbabilityBinding:
    target: PredictionTarget
    input_hash: str
    training_contract_hash: str
    source_cutoff: date
    label_cutoff: date
    price_snapshot_hash: str
    industry_content_hash: str
    training_run_hash: str
    # A refreshed publication with identical groupings keeps its semantic input identity.
    industry_snapshot: CurrentIndustrySnapshot = field(compare=False)
    training_calendar: tuple[date, ...] = field(kw_only=True)
    date_settings: V1TrainingSettings | int = field(kw_only=True)
    v2_window: V2EvaluationWindow | None = field(default=None, kw_only=True)

    def __post_init__(self) -> None:
        if (
            self.target.strategy is not Strategy.D25
            or not IsSha256Text(self.training_contract_hash) or not IsSha256Text(self.training_run_hash)
            or self.industry_snapshot.content_hash != self.industry_content_hash
            or BuildTrainingInputHash(self.price_snapshot_hash, self.industry_content_hash) != self.input_hash
            or (self.source_cutoff - self.label_cutoff).days < 5
            or not self.training_calendar or self.training_calendar[-1] != self.source_cutoff
        ):
            raise ValueError("d25_probability_identity_invalid")

    def check_dates(
        self,
        profile: ScoringProfileId,
        fitting: tuple[date, ...],
        calibration: tuple[date, ...],
        validation: tuple[date, ...],
        *,
        features: tuple[str, ...] = (),
    ) -> None:
        """Replay the fitted lane's split on the pinned trading calendar, including the T+5 tail."""
        settings = self.date_settings
        if (profile == "v2") != (self.v2_window is not None):
            raise ValueError("d25_probability_artifact_contract_mismatch")
        if profile == "v1":
            if not isinstance(settings, V1TrainingSettings) or (
                ContentHash((LEARNED_RANK_CONTRACT, settings)) != self.training_contract_hash
            ):
                raise ValueError("d25_probability_artifact_contract_mismatch")
            split = BuildLearnedRankDateSplit(self.training_calendar, settings, maturity_sessions=5)
            expected = split.fitting, split.calibration, split.validation
        else:
            if type(settings) is not int:
                raise ValueError("d25_probability_artifact_contract_mismatch")
            history = MatchV2D25Features(features).history_sessions if profile == "v2" else None
            lane = StandardD25Profile(profile, history_sessions=history)
            diagnostic = BuildProfileDiagnosticPlan(
                self.training_calendar,
                source_cutoff=self.source_cutoff,
                fit_sessions=settings,
                v2_window=self.v2_window,
                history_sessions=lane.history_sessions,
                algorithm=lane.algorithm,
            )
            if self.training_run_hash != ProfileTrainingRunId(
                profile,
                self.input_hash,
                self.target,
                diagnostic,
                self.training_contract_hash,
            ):
                raise ValueError("d25_probability_training_run_mismatch")
            expected = (
                diagnostic.fitting_dates + diagnostic.early_stopping_dates,
                diagnostic.calibration_dates,
                diagnostic.validation_dates,
            )
        if (fitting, calibration, validation) != expected or validation[-1] != self.label_cutoff:
            raise ValueError("d25_probability_evidence_dates_invalid")


@dataclass(frozen=True, slots=True)
class D25ProbabilityModel:
    profile: ScoringProfileId
    binding: D25ProbabilityBinding
    features: tuple[str, ...]
    fitting_dates: tuple[date, ...]
    calibration_dates: tuple[date, ...]
    calibration: ProbabilityCalibration
    industry_models: tuple[tuple[str, D25Model], ...]
    assessment: D25ProbabilityAssessment
    trained_at: datetime

    def receipt(self, identity: str) -> D25ProbabilityReceipt:
        return D25ProbabilityReceipt(identity, self.assessment, self.calibration, self.trained_at, len(self.industry_models))


@dataclass(frozen=True, slots=True)
class _D25Predictor:
    model: D25ProbabilityModel
    model_hash: str
    scorers: Mapping[str, Callable[[Sequence[ModelInput]], np.ndarray]]

    @property
    def profile_id(self) -> ScoringProfileId:
        return self.model.profile

    @property
    def model_id(self) -> str:
        return D25_MODEL_IDS[self.profile_id]

    @property
    def feature_ids(self) -> tuple[str, ...]:
        if self.profile_id == "v5":
            return self.model.features[:-len(SEQUENCE_FEATURE_IDS)]
        return self.model.features

    @property
    def exposure_contract(self) -> ExposureContract:
        return TRAINED_HEAD_EXPOSURE_CONTRACT

    @property
    def industry_ids(self) -> tuple[str, ...]:
        return tuple(industry for industry in self.scorers if industry)

    def predict(self, inputs: Sequence[ModelInput]) -> tuple[ModelPrediction, ...]:
        if len({item.code for item in inputs}) != len(inputs):
            raise ValueError("D25 model inputs require unique codes")
        grouped: dict[str, list[ModelInput]] = {}
        for item in inputs:
            if len(item.alpha_features) != len(self.feature_ids) or self.profile_id != "v1" and not item.industry:
                raise ValueError("d25_probability_model_input_invalid")
            industry = "" if self.profile_id in {"v1", "v3"} else item.industry
            if industry not in self.scorers:
                raise ValueError("d25_probability_industry_model_missing")
            grouped.setdefault(industry, []).append(item)
        predictions: dict[str, ModelPrediction] = {}
        for industry, selected in grouped.items():
            score_batch = self.scorers[industry]
            for start in range(0, len(selected), 256):
                batch = selected[start : start + 256]
                scores = score_batch(batch)
                probabilities = CalibratedOutcomes(scores, self.model.calibration, allow_missing=True)
                for item, score, outcome in zip(batch, scores, probabilities, strict=True):
                    valid = np.isfinite(outcome).all()
                    predictions[item.code] = ModelPrediction(
                        item.code, target_probability=float(outcome[2]) if valid else None,
                        downside_probability=float(outcome[0]) if valid else None,
                        neutral_probability=float(outcome[1]) if valid else None,
                        rank_raw=float(score) if self.profile_id == "v3" and np.isfinite(score) else None,
                    )
        return tuple(predictions[item.code] for item in inputs)


def PublishD25Probability(model_root: Path, model: D25ProbabilityModel) -> str:
    """Validate the exact numerical document and its evidence before the atomic switch."""
    binding = model.binding
    metadata = {
        "profile": model.profile,
        "algorithm": _ALGORITHMS[model.profile],
        "target": binding.target.identity,
        "features": model.features,
        "input_hash": binding.input_hash,
        "training_contract_hash": binding.training_contract_hash,
        "training_run_hash": binding.training_run_hash,
        "source_cutoff": binding.source_cutoff.isoformat(),
        "label_cutoff": binding.label_cutoff.isoformat(),
        "price_snapshot_hash": binding.price_snapshot_hash,
        "industry_content_hash": binding.industry_content_hash,
        "industry_snapshot": ProjectTrainingIndustrySnapshot(binding.industry_snapshot),
        "implementation_hash": LaneTrainingImplementationIdentity(Strategy.D25, model.profile),
        "training_calendar": binding.training_calendar,
        "date_settings": (
            asdict(binding.date_settings) if isinstance(binding.date_settings, V1TrainingSettings)
            else {"fit_dates": binding.date_settings, **(asdict(binding.v2_window) if binding.v2_window else {})}
        ),
        "fitting_dates": tuple(day.isoformat() for day in model.fitting_dates),
        "calibration_dates": tuple(day.isoformat() for day in model.calibration_dates),
        "calibration": EncodeProbabilityCalibration(model.calibration),
        "trained_at": model.trained_at.isoformat(),
        "assessment": asdict(model.assessment),
    }
    documents = EncodeD25ModelDocuments(
        metadata, tuple((industry, _model_document(parameters)) for industry, parameters in model.industry_models),
    )
    _, publication, _ = _decode(documents, model.profile, binding.target)
    assert documents.model is not None
    PublishStrategyModelFiles(model_root / model.profile, Strategy.D25, documents.model, documents.metadata)
    return publication.model_hash


def RecoverD25ProbabilityModel(model_root: Path, profile: ScoringProfileId) -> None:
    def validate(directory: Path) -> None:
        _decode(ReadD25ModelDocuments(directory, include_model=True), profile, None)

    RecoverStrategyPublication(model_root / ParseScoringProfile(profile), Strategy.D25, validate)


def ReadD25ProbabilityReceipt(
    model_root: Path, profile: ScoringProfileId, binding: D25ProbabilityBinding,
) -> D25ProbabilityReceipt | None:
    """Reuse requires the complete validated model and matching semantic inputs."""
    try:
        _, publication, model = _read(model_root, profile, binding.target, include_model=True)
    except (D25ProbabilityModelMissingError, D25ProbabilityModelInvalidError):
        return None
    if model is None or model.binding != binding:
        return None
    return model.receipt(publication.model_hash)


def ReadD25Metadata(
    model_root: Path, profile: ScoringProfileId, *, cancel_requested: Callable[[], bool],
) -> tuple[D25ProbabilityBinding, ModelPublicationIdentity] | None:
    """Read verified input and publication identities in one metadata observation."""
    try:
        binding, publication, _ = _read(model_root, profile, None, include_model=False, cancel_requested=cancel_requested)
    except D25ProbabilityModelMissingError:
        return None
    return binding, publication


def LoadD25ScoringProfile(
    model_root: Path, profile: ScoringProfileId, target: PredictionTarget,
) -> LoadedScoringProfile:
    if profile == "v5" and find_spec("torch") is None:
        raise ImportError("D25 V5 requires torch")
    _, publication, model = _read(model_root, profile, target, include_model=True)
    assert model is not None
    return _scoring_profile(profile, publication, model)


def CaptureD25Publication(
    model_root: Path, profile: ScoringProfileId, target: PredictionTarget, expected_identity: str,
) -> tuple[bytes, bytes, datetime]:
    """Verify the model pair and scorer using the receipt from this training run."""
    documents = _read_documents(model_root, profile, include_model=True, cancel_requested=None)
    _, publication, model = _decode(documents, profile, target)
    if model is None or documents.model is None or publication.model_hash != expected_identity:
        raise ValueError("d25_share_publication_changed")
    _scoring_profile(profile, publication, model)
    return documents.model.encode("utf-8"), documents.metadata.encode("utf-8"), model.trained_at


def _scoring_profile(
    profile: ScoringProfileId, publication: ModelPublicationIdentity, model: D25ProbabilityModel,
) -> LoadedScoringProfile:
    if profile == "v5":
        from trader.training.infra.tra.network import ConfigureTraRuntime

        ConfigureTraRuntime(training=False)
    scorers: dict[str, Callable[[Sequence[ModelInput]], np.ndarray]] = {}
    for industry, parameters in model.industry_models:
        if isinstance(parameters, D25TreeModel):
            load = LoadD25RankerScorer if profile == "v3" else LoadD25ClassifierScorer
            scorers[industry] = load(parameters, len(model.features))
        elif isinstance(parameters, D25LogisticModel):
            scorers[industry] = LoadD25LogisticScorer(parameters)
        else:
            scorers[industry] = LoadD25TraScorer(parameters, len(model.features) - len(SEQUENCE_FEATURE_IDS))
    predictor = _D25Predictor(model, publication.model_hash, MappingProxyType(scorers))
    evidence = ProfileEvidence(
        "historical_unavailable", ("point_in_time_parity_unverified",), "manual_user_override",
        training_anchor="15:00_close_proxy", training_label_cutoff=publication.label_cutoff,
    )
    return LoadedScoringProfile(
        profile, {Strategy.D25: HeadRuntime(Strategy.D25, predictor, evidence)}, publications=(publication,),
    )


def ReadD25ProbabilityModel(loaded_profile: LoadedScoringProfile) -> D25ProbabilityModel:
    """Get the event evidence already verified when opening the scoring generation."""
    predictor = loaded_profile.heads[Strategy.D25].predictor
    if not isinstance(predictor, _D25Predictor):
        raise ValueError("d25_scoring_profile_has_no_probability_model")
    return predictor.model


def _model_document(model: D25Model) -> dict[str, object]:
    return EncodeD25Tra(model) if isinstance(model, D25TraModel) else asdict(model)


def _read_documents(
    model_root: Path, profile: ScoringProfileId, *, include_model: bool, cancel_requested: Callable[[], bool] | None,
) -> D25ModelDocuments:
    profile_root = model_root / ParseScoringProfile(profile)
    if IsSharedModels(model_root):
        pair = ReadSharedModel(
            model_root, profile, Strategy.D25, include_model=include_model, cancel_requested=cancel_requested,
        )
        if pair is None:
            raise FileNotFoundError("d25_probability_artifact_missing")
        model, metadata = pair
        return D25ModelDocuments(metadata.decode("utf-8"), model.decode("utf-8") if model is not None else None)
    if not model_root.exists():
        raise FileNotFoundError("d25_probability_artifact_missing")
    with ProfilePublicationLock(profile_root, 2.0 if include_model else 1.0, cancel_requested=cancel_requested):
        if profile_root.is_symlink():
            raise ValueError("d25_probability_directory_invalid")
        return ReadD25ModelDocuments(profile_root / Strategy.D25.value, include_model=include_model)


def _read(
    model_root: Path, profile: ScoringProfileId, target: PredictionTarget | None, *, include_model: bool,
    cancel_requested: Callable[[], bool] | None = None,
) -> tuple[D25ProbabilityBinding, ModelPublicationIdentity, D25ProbabilityModel | None]:
    if cancel_requested is not None and cancel_requested():
        raise InterruptedError("model_publication_observation_cancelled")
    try:
        documents = _read_documents(model_root, profile, include_model=include_model, cancel_requested=cancel_requested)
        if cancel_requested is not None and cancel_requested():
            raise InterruptedError("model_publication_observation_cancelled")
        decoded = _decode(documents, profile, target)
        if cancel_requested is not None and cancel_requested():
            raise InterruptedError("model_publication_observation_cancelled")
        return decoded
    except FileNotFoundError as exc:
        raise D25ProbabilityModelMissingError("d25_probability_artifact_missing") from exc
    except D25ProbabilityModelInvalidError:
        raise
    except (ValueError, NotADirectoryError, RecursionError, OverflowError) as exc:
        raise D25ProbabilityModelInvalidError("d25_probability_artifact_invalid_retrain_required") from exc


def _text(document: Mapping[str, object], name: str) -> str:
    value = document[name]
    if not isinstance(value, str):
        raise ValueError("d25_probability_metadata_field_invalid")
    return value


def _date_settings(
    profile: ScoringProfileId, value: object,
) -> tuple[V1TrainingSettings | int, V2EvaluationWindow | None]:
    if profile == "v1" and isinstance(value, dict):
        return ParseV1TrainingSettings(value), None
    keys = {"fit_dates"} | V2_WINDOW_FIELDS if profile == "v2" else {"fit_dates"}
    document = ParseD25ModelFields(value, keys)
    fit_dates = document["fit_dates"]
    if type(fit_dates) is not int or not 1 <= fit_dates <= MAX_PRODUCTION_FIT_DATES:
        raise ValueError("d25_probability_evidence_dates_invalid")
    return fit_dates, ParseV2Window(document) if profile == "v2" else None


def _decode(
    documents: D25ModelDocuments, profile: ScoringProfileId, target: PredictionTarget | None,
) -> tuple[D25ProbabilityBinding, ModelPublicationIdentity, D25ProbabilityModel | None]:
    doc, model_hash, metadata_hash = documents.decode_metadata(_KEYS)
    if profile == "v2":
        names = doc["features"]
        if not isinstance(names, list) or not all(isinstance(name, str) for name in names):
            raise ValueError("d25_probability_artifact_contract_mismatch")
        features = MatchV2D25Features(tuple(names)).model.names
    else:
        features = (
            LEARNED_RANK_FEATURE_IDS if profile == "v1"
            else StandardD25Profile(profile).head_for_strategy(Strategy.D25).feature_manifest.names
        )
    published_target = ParsePredictionTargetIdentity(_text(doc, "target"))
    if (
        doc["profile"] != profile or doc["algorithm"] != _ALGORITHMS[profile]
        or published_target is None or published_target.identity != doc["target"]
        or doc["features"] != list(features)
        or doc["implementation_hash"] != LaneTrainingImplementationIdentity(Strategy.D25, profile)
    ):
        raise ValueError("d25_probability_artifact_contract_mismatch")
    settings, window = _date_settings(profile, doc["date_settings"])
    binding = D25ProbabilityBinding(
        published_target, _text(doc, "input_hash"), _text(doc, "training_contract_hash"),
        date.fromisoformat(_text(doc, "source_cutoff")), date.fromisoformat(_text(doc, "label_cutoff")),
        _text(doc, "price_snapshot_hash"), _text(doc, "industry_content_hash"), _text(doc, "training_run_hash"),
        ParseTrainingIndustrySnapshot(doc["industry_snapshot"]),
        training_calendar=_dates(doc["training_calendar"]),
        date_settings=settings, v2_window=window,
    )
    if target is not None and target != binding.target:
        raise D25ProbabilityModelInvalidError(D25_PROBABILITY_TARGET_MISMATCH)
    fitting, calibration = _dates(doc["fitting_dates"]), _dates(doc["calibration_dates"])
    coefficients = DecodeProbabilityCalibration(doc["calibration"])
    if coefficients.downside is None:
        raise ValueError("downside_calibration_required")
    trained_at = datetime.fromisoformat(_text(doc, "trained_at"))
    assessment = _assessment(doc["assessment"])
    if bool(assessment.checkpoints) != (profile == "v5" and assessment.scored_rows > 0):
        raise ValueError("d25_checkpoint_assessment_invalid")
    binding.check_dates(profile, fitting, calibration, assessment.validation_dates, features=features)
    if trained_at.utcoffset() != timedelta(hours=8):
        raise ValueError("d25_probability_evidence_dates_invalid")
    quality = ModelQuality(
        trained_at, binding.source_cutoff, binding.label_cutoff,
        coefficients, assessment.validation_dates[0], assessment.validation_dates[-1],
        assessment.scored_rows, assessment.brier, assessment.baseline_brier, assessment.unavailable_reason is None,
    )
    publication = ModelPublicationIdentity(
        profile, Strategy.D25, model_hash, metadata_hash, binding.label_cutoff,
        binding.input_hash, binding.training_run_hash, probability_hash=model_hash, quality=quality,
    )
    if documents.model is None:
        return binding, publication, None
    parsed: list[tuple[str, D25Model]] = []
    for row in documents.decode_models(doc):
        if not isinstance(row, list) or len(row) != 2 or not isinstance(row[0], str):
            raise ValueError("d25_probability_model_invalid")
        parsed.append((row[0], _decode_model(row[1], profile, len(features))))
    industries = tuple(key for key, _ in parsed)
    if profile in {"v1", "v3"}:
        if industries != ("",):
            raise ValueError("d25_probability_market_model_invalid")
    else:
        known = {member.reference.industry_id for member in binding.industry_snapshot.members}
        if industries != tuple(sorted(set(industries))) or not set(industries) <= known:
            raise ValueError("d25_probability_industries_invalid")
    return binding, publication, D25ProbabilityModel(
        profile, binding, features, fitting, calibration, coefficients, tuple(parsed), assessment, trained_at,
    )


def _decode_model(value: object, profile: ScoringProfileId, width: int) -> D25Model:
    decoders: dict[ScoringProfileId, Callable[[object, int], D25Model]] = {
        "v1": DecodeD25Logistic, "v2": DecodeD25Classifier, "v3": DecodeD25Ranker, "v5": DecodeD25Tra,
    }
    return decoders[profile](value, width)


def _dates(value: object) -> tuple[date, ...]:
    if not isinstance(value, list) or not value or any(not isinstance(day, str) for day in value):
        raise ValueError("d25_probability_dates_invalid")
    days = tuple(date.fromisoformat(day) for day in value)
    if days != tuple(sorted(set(days))):
        raise ValueError("d25_probability_dates_invalid")
    return days


def _assessment(value: object) -> D25ProbabilityAssessment:
    raw = ParseD25ModelFields(value, {item.name for item in fields(D25ProbabilityAssessment)})

    def count(name: str) -> int:
        result = raw[name]
        if type(result) is not int:
            raise ValueError("d25_probability_assessment_counts_invalid")
        return result

    def metric(name: str) -> float | None:
        number = raw[name]
        return None if number is None else ParseD25ModelNumber(number)

    return D25ProbabilityAssessment(
        _dates(raw["validation_dates"]), () if raw["scored_dates"] == [] else _dates(raw["scored_dates"]),
        count("sample_rows"), count("labeled_rows"), count("scored_rows"), count("positive_rows"),
        count("training_rows"), count("training_positive_rows"), metric("brier"), metric("baseline_brier"),
        metric("downside_brier"), metric("neutral_brier"), metric("log_loss"),
        DecodeD25Checkpoints(raw["checkpoints"]),
    )


def DecodeD25Checkpoints(value: object) -> tuple[D25Checkpoint, ...]:
    if not isinstance(value, list) or len(value) > MAX_TRA_CHECKPOINTS:
        raise ValueError("d25_checkpoint_invalid")
    checkpoints = []
    for raw in value:
        fields_by_name = ParseD25ModelFields(raw, {item.name for item in fields(D25Checkpoint)})
        epoch, hits, seats = fields_by_name["epoch"], fields_by_name["hits"], fields_by_name["seats"]
        if type(epoch) is not int or type(hits) is not int or type(seats) is not int:
            raise ValueError("d25_checkpoint_invalid")
        checkpoints.append(D25Checkpoint(
            epoch, ParseD25ModelNumber(fields_by_name["downside_brier"]),
            ParseD25ModelNumber(fields_by_name["neutral_brier"]), ParseD25ModelNumber(fields_by_name["brier"]),
            ParseD25ModelNumber(fields_by_name["log_loss"]), hits, seats,
        ))
    return tuple(checkpoints)
