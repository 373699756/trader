"""Read-only sources for the current baseline identity audit."""

from __future__ import annotations

from dataclasses import dataclass
from html.parser import HTMLParser
from pathlib import Path

from trader.infra.serialization.canonical import FileSha256
from trader.infra.settings import RuntimeSettings
from trader.recommendation.domain.outcomes.prediction_target import PredictionTarget
from trader.recommendation.domain.publication.models import Strategy
from trader.recommendation.domain.scoring.profile_identity import SCORING_PROFILE_IDS, ScoringProfileId
from trader.recommendation.infra.settings.loading import LoadStrategySettings
from trader.training.application.baseline_identity_audit import BaselineIdentityEvidencePort
from trader.training.domain.evaluation.baseline_identity import BaselineIdentityClaim, SourceHash
from trader.training.domain.evaluation.tomorrow_historical import TOMORROW_HISTORICAL_SPEC
from trader.training.infra.model_bundles.profile_publication import ProfilePublicationBusyError
from trader.training.infra.research.tomorrow_historical_evidence import (
    TomorrowHistoricalEvidenceConflictError,
    TomorrowHistoricalEvidenceIndex,
)
from trader.training.infra.tomorrow.probability_model import LoadTomorrowProbabilityModel, TomorrowProbabilityModelPath


@dataclass(frozen=True)
class PackagedBaselineIdentityEvidence(BaselineIdentityEvidencePort):
    claims: tuple[BaselineIdentityClaim, ...]
    live_identity_available: bool = False

    def baseline_identity_claims(self) -> tuple[BaselineIdentityClaim, ...]:
        return self.claims


class _DocumentSections(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.sections: set[str] = set()

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag == "section":
            self.sections.update(value for name, value in attrs if name == "id" and value)


def _document_claims(path: Path) -> tuple[BaselineIdentityClaim, ...]:
    document = _DocumentSections()
    digest = None
    if path.is_file():
        content = path.read_bytes().decode("utf-8")
        document.feed(content)
        document.close()
        digest = SourceHash(content)
    return tuple(
        BaselineIdentityClaim(
            name,
            "present",
            "present" if section in document.sections else None,
            f"{path}#{section}",
            digest or SourceHash(f"{path}#{section}"),
        )
        for name, section in (("strategy_document_present", "c"), ("business_design_document_present", "b"))
    )


def LoadBaselineIdentityEvidence(runtime: RuntimeSettings) -> PackagedBaselineIdentityEvidence:
    strategy = LoadStrategySettings(runtime.strategy_config_path)
    strategy_hash = FileSha256(runtime.strategy_config_path)
    model_claims = tuple(
        _tomorrow_model_claim(runtime, profile, strategy.prediction_targets.for_profile(profile, Strategy.TOMORROW))
        for profile in SCORING_PROFILE_IDS
    )
    historical_root = runtime.data_paths.research(strategy.scoring_profile) / "experiments"
    historical_evidence = TomorrowHistoricalEvidenceIndex(historical_root)
    historical_source = str(historical_root / TOMORROW_HISTORICAL_SPEC.research_identity / "historical-report.json")
    historical_conflict = False
    try:
        historical_report = historical_evidence.read_report_payload()
    except TomorrowHistoricalEvidenceConflictError:
        historical_report = None
        historical_conflict = True
    historical_report_hash = _optional_text(historical_report, "content_hash")
    historical_model_hash = _optional_text(historical_report, "model_artifact_hash")
    historical_status = "artifact_conflict" if historical_conflict else _optional_text(historical_report, "status")
    historical_hash_source = historical_report_hash or SourceHash(historical_source)
    historical_binding = (
        "conflict" if historical_conflict else "bound" if historical_report_hash and historical_model_hash else None
    )
    claims = (
        BaselineIdentityClaim(
            "configured_profile",
            strategy.scoring_profile,
            strategy.scoring_profile,
            str(runtime.strategy_config_path),
            strategy_hash,
        ),
        *model_claims,
        BaselineIdentityClaim(
            "historical_screening_conclusion",
            "historical_rejected",
            historical_status,
            historical_source,
            historical_hash_source,
            required=False,
        ),
        BaselineIdentityClaim(
            "historical_model_report_binding",
            "bound",
            historical_binding,
            historical_source,
            historical_hash_source,
            required=False,
        ),
        BaselineIdentityClaim(
            "strategy_source_hash",
            strategy_hash,
            strategy_hash,
            str(runtime.strategy_config_path),
            strategy_hash,
        ),
        *_document_claims(runtime.project_root / "docs/index.html"),
        BaselineIdentityClaim(
            "live_runtime_identity",
            "available",
            None,
            "running-runtime",
            SourceHash("running-runtime"),
            required=False,
        ),
    )
    return PackagedBaselineIdentityEvidence(claims)


def _tomorrow_model_claim(
    runtime: RuntimeSettings, profile: ScoringProfileId, target: PredictionTarget,
) -> BaselineIdentityClaim:
    models = runtime.data_paths.models
    source = str(TomorrowProbabilityModelPath(models, profile))
    identity = SourceHash(source)
    actual: str | None = None
    try:
        loaded = LoadTomorrowProbabilityModel(models, profile, target, project_root=runtime.project_root)
    except (OSError, ProfilePublicationBusyError, ValueError):
        actual = "artifact_conflict"
    else:
        if loaded is not None:
            actual, identity = loaded.model.target.identity, loaded.identity
    return BaselineIdentityClaim(
        f"tomorrow_probability_{profile}_target_{target.threshold_bps}", target.identity, actual, source, identity,
    )


def _optional_text(payload: dict[str, object] | None, name: str) -> str | None:
    if payload is None:
        return None
    value = payload.get(name)
    return value if isinstance(value, str) else None


__all__ = ["PackagedBaselineIdentityEvidence", "LoadBaselineIdentityEvidence"]
