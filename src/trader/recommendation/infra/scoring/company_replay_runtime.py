"""Rebuild one production scoring head and its discovery cut from an isolated copy."""

from __future__ import annotations

from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from dataclasses import replace
from datetime import datetime
from itertools import chain, islice
from pathlib import Path
from types import MappingProxyType

import numpy as np

from trader.infra.regular_file import ReadRegularFile
from trader.infra.settings import LoadRuntimeSettings, RuntimeSettings
from trader.recommendation.application.pipeline.candidate_pool.candidate_builder import (
    FindModelEligibleCodes,
    MaximumCandidateQuoteAgeSeconds,
    RequiredCandidateHistorySessions,
    RequiresProfileHistoryWindow,
)
from trader.recommendation.application.pipeline.dynamic_filter.filter_executor import (
    FilterFeatureCandidates,
    ScoredSelectionIdentity,
    ScoredSelectionOptions,
)
from trader.recommendation.application.pipeline.final_selection.freeze_projection import ScoredProjectionInputs
from trader.recommendation.application.pipeline.local_score.model_capability import PublishedModelScoringService
from trader.recommendation.application.pipeline.policy import RecommendationPolicy
from trader.recommendation.application.pipeline.quality_check.input_quality_service import (
    HasTransientCandidateGap,
    PrepareNativeQualityBatch,
)
from trader.recommendation.application.ports.loaded_profile import (
    HeadRuntime,
    LoadedScoringProfile,
    ModelInput,
    ModelScoreBatch,
    ModelScoringContext,
    ModelScoringPort,
    ProfileEvidence,
)
from trader.recommendation.application.ports.scoring import ScoredNativeInput
from trader.recommendation.application.runtime.schedule import FREEZE_TIME, SHANGHAI
from trader.recommendation.domain.candidate.filters import QuoteFreshnessBasis
from trader.recommendation.domain.market.models import FeatureSnapshot
from trader.recommendation.domain.market.quote_freshness import IsProvisionalClose
from trader.recommendation.domain.outcomes.prediction_target import PredictionTarget
from trader.recommendation.domain.publication.historical_freeze import HistoricalFreezeRecord
from trader.recommendation.domain.publication.model_use import ModelUse
from trader.recommendation.domain.publication.models import Strategy
from trader.recommendation.domain.scoring.profile_identity import (
    SCORING_PROFILE_IDS,
    ParseScoringProfile,
    ScoringProfileId,
)
from trader.recommendation.domain.selection.scored_selection import PlanQuoteRefresh
from trader.recommendation.infra import policy_settings
from trader.recommendation.infra.scoring.profile_factory import BuildProfileScoring
from trader.recommendation.infra.settings.loading import LoadProfileStrategySettings
from trader.recommendation.infra.settings.models import StrategySettings
from trader.training.application.terminal_holdout_execution import ResearchCancelledError
from trader.training.domain.model_publication import ModelPublicationIdentity
from trader.training.infra.d25 import probability_model as d25
from trader.training.infra.d25.model_document import ReadD25ModelDocuments
from trader.training.infra.d25.tree import D25TreeModel
from trader.training.infra.d25.v1.model import D25LogisticModel, LoadD25LogisticScorer
from trader.training.infra.d25.v2.probability import LoadD25ClassifierScorer
from trader.training.infra.d25.v3.probability import LoadD25RankerScorer
from trader.training.infra.d25.v5.probability import LoadD25TcnScorer
from trader.training.infra.tcn.manifest import SEQUENCE_FEATURE_IDS
from trader.training.infra.tomorrow import probability_model as tomorrow
from trader.training.infra.training_settings import LoadRuntimeTrainingSettings


@contextmanager
def _replay_computation(profile: ScoringProfileId) -> Iterator[None]:
    """Apply the production V5 inference policy without changing subsequent jobs."""
    if profile != "v5":
        yield
        return
    try:
        from torch.random import fork_rng

        from trader.training.infra.tcn.network import ConfigureTcnRuntime, PreserveTcnRuntime
    except ImportError as exc:
        raise ValueError("company_replay_tensor_dependency_missing") from exc
    with PreserveTcnRuntime(), fork_rng(devices=[]):
        ConfigureTcnRuntime(training=False)
        yield


class _ReplayTcnScoring(PublishedModelScoringService):
    def score(
        self,
        strategy: Strategy,
        features: Sequence[FeatureSnapshot],
        *,
        context: ModelScoringContext | None = None,
    ) -> ModelScoreBatch | None:
        with _replay_computation("v5"):
            return super().score(strategy, features, context=context)


def BuildCompanyReplayRuntime(
    model_root: Path,
    config_path: Path,
    native: ScoredNativeInput,
    profile: ScoringProfileId,
    target: PredictionTarget,
    use: ModelUse,
    discovery_at: datetime,
    discovery_version: str,
    *,
    cancel_requested: Callable[[], bool],
    fallback_record: HistoricalFreezeRecord | None = None,
    expected_publication: ModelPublicationIdentity | None = None,
) -> tuple[RecommendationPolicy, ScoredProjectionInputs]:
    """Read an exact frozen generation without a publication lock, recovery or substitution."""
    def check() -> None:
        if cancel_requested():
            raise ResearchCancelledError("research_cancelled")

    check()
    profile = ParseScoringProfile(profile)
    _require_cut(native, target, use, discovery_at, discovery_version, fallback_record)
    settings, strategy = LoadCompanyReplaySettings(config_path, native.config_version)
    targets = strategy.prediction_targets
    if strategy.scoring_profile != profile or targets.for_profile(profile, native.strategy) != target:
        raise ValueError("company_replay_configuration_mismatch")
    policy = policy_settings.BuildRecommendationPolicy(
        strategy, quote_sessions=policy_settings.BuildCadencePolicy(settings.pipeline).sessions,
    )
    training = LoadRuntimeTrainingSettings(settings.project_root, profile)
    directory = model_root / profile / native.strategy.value
    if directory.absolute() != directory.resolve(strict=True) or not directory.is_dir():
        raise ValueError("company_replay_model_directory_invalid")
    check()
    with _replay_computation(profile):
        predictor = None
        loaded = None
        if native.strategy is Strategy.TOMORROW:
            predictor = _read_tomorrow(
                directory,
                settings.project_root,
                profile,
                target,
                check,
            )
            publication = predictor.publication
        else:
            loaded = _read_d25(directory, profile, target, check)
            publication, = loaded.publications
        _require_publication(publication, profile, native.strategy, use)
        if expected_publication is not None and publication != expected_publication:
            raise ValueError("company_replay_preclose_publication_mismatch")
        scoring = BuildProfileScoring(
            profile,
            loaded,
            history_sessions=training.history_sessions,
            model_failure="production_model_missing",
            maintenance=None,
            tomorrow_target=targets.for_profile(profile, Strategy.TOMORROW),
            d25_target=targets.for_profile(profile, Strategy.D25),
            tomorrow_predictor=predictor,
        )
    if profile == "v5":
        scoring = _ReplayTcnScoring(scoring.capability)
    check()
    status = scoring.status()
    head = status.heads.get(native.strategy) if status is not None else None
    if (
        head is None or not head.is_enabled or not head.production_authority
        or (head.profile_id, head.prediction_target, head.model_hash) != (profile, target, use.model_hash)
    ):
        raise ValueError("company_replay_scoring_head_mismatch")
    runtime = _discovery(
        native,
        policy,
        scoring,
        discovery_at,
        discovery_version,
    )
    check()
    return policy, runtime


def LoadCompanyReplayRuntimeSettings(config_path: Path) -> RuntimeSettings:
    """Require a self-contained runtime before loading any strategy for capture or replay."""
    if (
        config_path.name != "runtime.json" or config_path.parent.name != "config"
        or config_path.absolute() != config_path.resolve(strict=True)
    ):
        raise ValueError("company_replay_configuration_outside_copy")
    # Reject indirect paths and non-regular configuration sections before using the production parsers.
    for index, path in enumerate(config_path.parent.iterdir()):
        if index >= 256 or path.is_symlink():
            raise ValueError("company_replay_configuration_directory_invalid")
        if path.suffix == ".json" and (not path.is_file() or path.stat().st_size > 16 * 1024**2):
            raise ValueError("company_replay_configuration_file_invalid")
    settings = LoadRuntimeSettings(config_path, offline=True)
    if settings.strategy_config_path != config_path.resolve().with_name("strategy.json"):
        raise ValueError("company_replay_strategy_outside_copy")
    return settings


def LoadCompanyReplaySettings(config_path: Path, config_version: str) -> tuple[RuntimeSettings, StrategySettings]:
    """Bind the exact runtime and strategy contents shared by scoring and company projection."""
    settings = LoadCompanyReplayRuntimeSettings(config_path)
    matches = tuple(
        item for item in LoadProfileStrategySettings(settings.strategy_config_path, SCORING_PROFILE_IDS)
        if f"{settings.config_version}+{item.strategy_version}" == config_version
    )
    if len(matches) != 1 or matches[0].company_scoring.enabled:
        raise ValueError("company_replay_configuration_mismatch")
    return settings, matches[0]


def VerifyCompanyReplayModels(
    root: Path, strategy: StrategySettings, captured_at: datetime, check: Callable[[], None],
) -> tuple[ModelPublicationIdentity, ...]:
    """Report only decoded copies. The freeze must still prove actual model use."""
    profile = strategy.scoring_profile
    targets = strategy.prediction_targets
    directory = root / "models" / profile
    check()
    with _replay_computation(profile):
        predictor = _read_tomorrow(
            directory / "tomorrow", root, profile, targets.for_profile(profile, Strategy.TOMORROW), check,
        )
        loaded = _read_d25(directory / "d25", profile, targets.for_profile(profile, Strategy.D25), check)
    publications = (predictor.publication, *loaded.publications)
    for publication in publications:
        if publication.quality is None or publication.quality.trained_at > captured_at:
            raise ValueError("company_replay_model_unavailable_at_capture")
    check()
    return publications


def ReplayClose(
    native: ScoredNativeInput, discovery_at: datetime, fallback_record: HistoricalFreezeRecord | None,
) -> datetime:
    """Always cap non-quote inputs at close. Only a saved first fallback binds a later quote cut."""
    close = datetime.combine(native.trade_date, FREEZE_TIME, SHANGHAI)
    if (
        native.preview_context is not None or discovery_at.utcoffset() != close.utcoffset()
        or discovery_at.date() != native.trade_date or discovery_at > native.evaluated_at
    ):
        raise ValueError("company_replay_discovery_cut_invalid")
    if fallback_record is None:
        if native.evaluated_at != close:
            raise ValueError("company_replay_strict_cut_invalid")
        return close
    freeze = fallback_record.freeze
    use = freeze.model_use
    if (
        fallback_record.commit_kind != "close_fallback" or native.phase != "close_fallback"
        or freeze.is_formal is not True or freeze.strategy is not native.strategy
        or freeze.trade_date != native.trade_date or fallback_record.committed_at.date() != native.trade_date
        or not close <= discovery_at <= native.evaluated_at <= freeze.observed_at <= fallback_record.committed_at
        or native.evaluated_at == close or use is None
        or not native.evaluated_at <= use.generated_at <= fallback_record.committed_at
        or any(IsProvisionalClose(row.quote, discovery_at) for row in native.market_features)
    ):
        raise ValueError("company_replay_fallback_cut_invalid")
    return close


def _require_cut(
    native: ScoredNativeInput,
    target: PredictionTarget,
    use: ModelUse,
    discovery_at: datetime,
    discovery_version: str,
    fallback_record: HistoricalFreezeRecord | None,
) -> None:
    cutoff = ReplayClose(native, discovery_at, fallback_record)
    # A directed quote replaces the market row in the final audit. Check both original cuts.
    if any(
        fact.observed_at > min(cutoff, input_at)
        for rows, input_at in ((native.market_features, discovery_at), (native.candidate_features, native.evaluated_at))
        for row in rows
        for fact in row.external_risk_facts
    ):
        raise ValueError("company_replay_risk_fact_after_cut")
    age = MaximumCandidateQuoteAgeSeconds(native.strategy)
    latest = max(row.quote.source_time for row in chain(native.market_features, native.candidate_features))
    revision = discovery_version.removeprefix("market:")
    if (
        target.strategy is not native.strategy or native.strategy not in (Strategy.D25, Strategy.TOMORROW)
        or fallback_record is not None and use != fallback_record.freeze.model_use
        or native.preselect_max_age_seconds != age or native.score_max_age_seconds != age
        or not discovery_version.startswith("market:") or not revision.isascii() or not revision.isdecimal()
        or revision.startswith("0")
        or not use.quality.trained_at <= use.adopted_at <= min(discovery_at, cutoff)
        or use.generated_at < native.evaluated_at
        or use.quality.source_cutoff > native.trade_date or use.quote_as_of != latest
        or any(
            max(row.observed_at, row.quote.received_time, row.quote.source_time) > discovery_at
            or any(
                item.published_at > discovery_at or item.received_at is not None and item.received_at > discovery_at
                for item in row.evidence
            )
            for row in native.market_features
        )
    ):
        raise ValueError("company_replay_model_or_discovery_cut_invalid")


def _require_publication(
    publication: ModelPublicationIdentity, profile: ScoringProfileId, strategy: Strategy, use: ModelUse,
) -> None:
    if (
        (publication.profile_id, publication.strategy, publication.model_hash) != (profile, strategy, use.model_hash)
        or publication.probability_hash != use.model_hash or publication.quality != use.quality
        or publication.label_cutoff != use.quality.label_cutoff
    ):
        raise ValueError("company_replay_model_publication_mismatch")


def _read_tomorrow(
    directory: Path,
    project_root: Path,
    profile: ScoringProfileId,
    target: PredictionTarget,
    check: Callable[[], None],
) -> tomorrow.LoadedTomorrowProbabilityModel:
    # The live loader takes an on-disk publication lock. Use its original bounded JSON codec on the copy.
    if {path.name for path in islice(directory.iterdir(), 3)} != {"model.json", "metadata.json"}:
        raise ValueError("company_replay_model_files_invalid")
    metadata = ReadRegularFile(directory / "metadata.json", maximum_bytes=tomorrow._MAX_METADATA_BYTES)
    check()
    model = ReadRegularFile(directory / "model.json", maximum_bytes=tomorrow._MAX_MODEL_BYTES)
    check()
    predictor = tomorrow._decode_model(
        model,
        metadata,
        profile,
        project_root,
        target,
    )
    if predictor is None:
        raise ValueError("company_replay_tomorrow_predictor_missing")
    return predictor


def _read_d25(
    directory: Path,
    profile: ScoringProfileId,
    target: PredictionTarget,
    check: Callable[[], None],
) -> LoadedScoringProfile:
    # Keep training source hashes intact. Its public profile loader always acquires a writable lock.
    documents = ReadD25ModelDocuments(directory, include_model=True)
    check()
    _, publication, model = d25._decode(documents, profile, target)
    if model is None:
        raise ValueError("company_replay_d25_predictor_missing")
    scorers: dict[str, Callable[[Sequence[ModelInput]], np.ndarray]] = {}
    for industry, parameters in model.industry_models:
        check()
        if isinstance(parameters, D25TreeModel):
            load = LoadD25RankerScorer if profile == "v3" else LoadD25ClassifierScorer
            scorers[industry] = load(parameters, len(model.features))
        elif isinstance(parameters, D25LogisticModel):
            scorers[industry] = LoadD25LogisticScorer(parameters)
        else:
            scorers[industry] = LoadD25TcnScorer(parameters, len(model.features) - len(SEQUENCE_FEATURE_IDS))
    predictor = d25._D25Predictor(model, publication.model_hash, MappingProxyType(scorers))
    evidence = ProfileEvidence(
        "historical_unavailable",
        ("point_in_time_parity_unverified",),
        "manual_user_override",
        training_anchor="15:00_close_proxy",
        training_label_cutoff=publication.label_cutoff,
    )
    return LoadedScoringProfile(
        profile, {Strategy.D25: HeadRuntime(Strategy.D25, predictor, evidence)}, publications=(publication,),
    )


def _discovery(
    native: ScoredNativeInput,
    policy: RecommendationPolicy,
    scoring: ModelScoringPort,
    discovery_at: datetime,
    discovery_version: str,
) -> ScoredProjectionInputs:
    strategy = native.strategy
    age = MaximumCandidateQuoteAgeSeconds(strategy)
    eligibility = None if native.phase == "close_fallback" else scoring
    history = RequiredCandidateHistorySessions(eligibility, strategy)
    population = FilterFeatureCandidates(
        native.market_features,
        policy,
        ScoredSelectionOptions(
            evaluated_at=discovery_at,
            max_age_seconds=age,
            population_evaluated_at=discovery_at,
            population_max_age_seconds=age,
            population_quote_freshness_basis=QuoteFreshnessBasis.RECEIPT,
            phase="candidate_discovery",
            strategy=strategy,
            minimum_history_sessions=history,
            model_input_eligible_codes=FindModelEligibleCodes(eligibility, strategy, native.market_features),
            require_profile_history_window=RequiresProfileHistoryWindow(scoring, strategy),
        ),
        ScoredSelectionIdentity(native.trade_date, discovery_version, discovery_version),
    )
    plan = PlanQuoteRefresh(population)
    if native.requested_codes != plan.qualified_codes():
        raise ValueError("company_replay_discovery_requests_mismatch")
    transient = (
        HasTransientCandidateGap(plan) if eligibility is None
        else len(native.candidate_features) != len(native.requested_codes)
    )
    runtime = ScoredProjectionInputs(
        model_scoring=scoring,
        population_qualifications=population,
        candidate_stage_counts=plan.stage_counts,
        preselection_transient_invalid=transient,
    )
    return replace(runtime, quality_batch=PrepareNativeQualityBatch(native, policy.hard_filter, history, runtime.monotonic))


__all__ = [
    "BuildCompanyReplayRuntime",
    "LoadCompanyReplayRuntimeSettings",
    "LoadCompanyReplaySettings",
    "ReplayClose",
    "VerifyCompanyReplayModels",
]
