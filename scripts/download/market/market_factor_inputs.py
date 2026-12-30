"""Read-only, fixed local inputs for real supplier comparisons."""

from __future__ import annotations

import time
from collections.abc import Mapping
from dataclasses import dataclass, replace
from datetime import date, datetime
from pathlib import Path
from types import MappingProxyType
from zoneinfo import ZoneInfo

from trader.download.infra.current_industry_publication import CurrentIndustryCache
from trader.download.infra.published_history_snapshot import SQLitePublishedHistorySnapshot
from trader.download.infra.reference_index import SQLiteReferenceIndex
from trader.infra.market_data.observations import SourceObservation
from trader.infra.settings import LoadRuntimeSettings
from trader.infra.sqlite_policy import SQLiteIoPolicy
from trader.recommendation.application.pipeline.policy import RecommendationPolicy
from trader.recommendation.application.ports.loaded_profile import ModelScoringPort
from trader.recommendation.domain.market.history_metrics import BuildHistoryContext, DailyBar, HistoryContext
from trader.recommendation.domain.market.industry import QuoteWithIndustry
from trader.recommendation.domain.market.models import FeatureSnapshot, ModelIndustryReference
from trader.recommendation.domain.market.price_basis import HistoryPriceAnchor
from trader.recommendation.domain.market.tomorrow_probability import TOMORROW_FEATURE_NAMES
from trader.recommendation.domain.publication.models import Strategy
from trader.recommendation.domain.scoring.profile_identity import ScoringProfileId
from trader.recommendation.infra.market_data.published_history_bars import QfqBars
from trader.recommendation.infra.market_data.published_references import PublishedReferences
from trader.recommendation.infra.normalization.features import FeatureBuilder
from trader.recommendation.infra.policy_settings import BuildRecommendationPolicy
from trader.recommendation.infra.scoring.profile_factory import BuildProfileScoring
from trader.recommendation.infra.settings.loading import LoadStrategySettings
from trader.training.infra.d25.probability_model import LoadD25ScoringProfile
from trader.training.infra.tomorrow.probability_model import LoadTomorrowProbabilityModel
from trader.training.infra.training_settings import LoadD25TrainingSettings


@dataclass(frozen=True)
class FixedReferences:
    observations: tuple[SourceObservation, ...]
    model_industries: Mapping[str, ModelIndustryReference]
    open_dates: tuple[date, ...]
    versions: tuple[str, ...]
    industry_read_ms: float = 0.0

    def __post_init__(self) -> None:
        object.__setattr__(self, "model_industries", MappingProxyType(dict(self.model_industries)))


@dataclass(frozen=True)
class ModelFeatureRequirements:
    strategy: Strategy
    feature_ids: tuple[str, ...]
    requires_industry: bool

    def __post_init__(self) -> None:
        if not self.feature_ids or len(set(self.feature_ids)) != len(self.feature_ids):
            raise ValueError("active model feature identities are invalid")


@dataclass(frozen=True)
class FactorInputs:
    profile: ScoringProfileId
    policy: RecommendationPolicy
    builder: FeatureBuilder
    models: ModelScoringPort
    model_heads: tuple[ModelFeatureRequirements, ...]
    histories: Mapping[str, tuple[DailyBar, ...]]
    contexts: Mapping[str, HistoryContext]
    price_anchors: Mapping[str, tuple[HistoryPriceAnchor, ...]]
    snapshot_hash: str
    config_version: str
    preparation_ms: Mapping[str, float]
    history_sessions: int


def ReadReferences(reference_root: Path, at: datetime, *, sqlite_policy: SQLiteIoPolicy) -> FixedReferences:
    """Read the same fixed publications as recommendation, without supplier clients."""
    started = time.monotonic()
    publication = SQLiteReferenceIndex(reference_root / "company_st.sqlite3", sqlite_policy=sqlite_policy)
    references = PublishedReferences(
        publication.read,
        publication.identity,
        CurrentIndustryCache(reference_root / "industry.sqlite3", sqlite_policy=sqlite_policy).read_reference_rows,
        max_age_seconds=30 * 86400,
    )
    references.initialize()
    reference = references.reference()
    if reference is None or reference.checked_at > at:
        raise RuntimeError("published_reference_unavailable")
    observations = references.security_observations()
    return FixedReferences(
        observations,
        references.model_industries(tuple(item.subject_key for item in observations)),
        reference.open_dates,
        tuple(sorted(references.versions().values())),
        (time.monotonic() - started) * 1000,
    )


def LoadFactorInputs(
    config: Path, history_root: Path, profile: ScoringProfileId, codes: tuple[str, ...], at: datetime, *, sqlite_policy: SQLiteIoPolicy
) -> FactorInputs:
    if profile not in ("v2", "v3"):
        raise ValueError("market_factor_inputs_unsupported_profile")
    started = time.monotonic()
    settings = LoadRuntimeSettings(config)
    strategy = LoadStrategySettings(settings.strategy_config_path, scoring_profile=profile)
    training = LoadD25TrainingSettings(settings.project_root, profile)
    cache = SQLitePublishedHistorySnapshot(history_root, sqlite_policy=sqlite_policy)
    manifest = cache.manifest()
    if manifest is None:
        raise RuntimeError("qfq_snapshot_unavailable")
    # V2 keeps the local MA60 context and counts only pre-signal bars for model eligibility.
    lookback = max(61, training.history_sessions)
    sessions = min(len(manifest.calendar_dates), lookback + int(profile == "v2"))
    windows = cache.read_windows(manifest, codes, sessions=sessions)
    signal = at.astimezone(ZoneInfo("Asia/Shanghai")).date().isoformat()
    histories = {
        window.code: (
            tuple(bar for bar in QfqBars(window) if bar.trade_date < signal)[-lookback:]
            if profile == "v2" else HistoryAtCut(QfqBars(window), at)
        )
        for window in windows
    }
    price_anchors = {
        window.code: tuple(
            HistoryPriceAnchor(cell.trade_date, cell.unadjusted.close_price, cell.qfq.close_price)
            for cell in window.cells
            if cell.status == "complete"
            and cell.unadjusted is not None
            and cell.qfq is not None
            and cell.unadjusted.close_price is not None
            and cell.qfq.close_price is not None
        )
        for window in windows
    }
    verified = cache.manifest()
    if verified is None or verified.snapshot_hash != manifest.snapshot_hash:
        raise RuntimeError("qfq_snapshot_changed")
    read_ms = (time.monotonic() - started) * 1000
    started = time.monotonic()
    tomorrow_target = strategy.prediction_targets.for_profile(profile, Strategy.TOMORROW)
    d25_target = strategy.prediction_targets.for_profile(profile, Strategy.D25)
    loaded = LoadD25ScoringProfile(settings.data_paths.models, profile, d25_target)
    d25_predictor = loaded.heads[Strategy.D25].predictor
    model_heads = (
        ModelFeatureRequirements(Strategy.TOMORROW, TOMORROW_FEATURE_NAMES, False),
        ModelFeatureRequirements(Strategy.D25, d25_predictor.feature_ids, d25_predictor.exposure_contract.requires_industry),
    )
    models = BuildProfileScoring(
        profile, loaded, history_sessions=training.history_sessions, model_failure="",
        maintenance=None,
        tomorrow_predictor=LoadTomorrowProbabilityModel(
            settings.data_paths.models, profile, tomorrow_target, project_root=settings.project_root,
        ),
        tomorrow_target=tomorrow_target, d25_target=d25_target,
    )
    model_ms = (time.monotonic() - started) * 1000
    history_sessions = max(models.history_required_sessions(target) for target in (Strategy.TOMORROW, Strategy.D25))
    started = time.monotonic()
    contexts = {code: BuildHistoryContext(bars, lookback_sessions=lookback) for code, bars in histories.items()}
    context_ms = (time.monotonic() - started) * 1000
    builder = FeatureBuilder(
        strategy.news_signal,
        strategy.tomorrow_tail_signal,
        strategy.market_regime,
        strategy.long_research,
        strategy.feature_component_weights,
        model_momentum_horizons=training.momentum_horizons,
    )
    return FactorInputs(
        profile=profile,
        policy=BuildRecommendationPolicy(strategy),
        builder=builder,
        models=models,
        model_heads=model_heads,
        histories=MappingProxyType(histories),
        contexts=MappingProxyType(contexts),
        price_anchors=MappingProxyType(price_anchors),
        snapshot_hash=manifest.snapshot_hash,
        config_version=settings.config_version + ":" + strategy.strategy_version,
        preparation_ms=MappingProxyType(
            {"qfq_read_validate": read_ms, "history_context_build": context_ms, "model_load": model_ms}
        ),
        history_sessions=history_sessions,
    )


def AttachModelIndustries(
    features: tuple[FeatureSnapshot, ...], references: FixedReferences
) -> tuple[FeatureSnapshot, ...]:
    return tuple(
        replace(
            item,
            quote=QuoteWithIndustry(
                item.quote, references.model_industries.get(item.quote.code), item.observed_at.date()
            ),
            model_industry=references.model_industries.get(item.quote.code),
        )
        for item in features
    )


def HistoryAtCut(bars: tuple[DailyBar, ...], at: datetime) -> tuple[DailyBar, ...]:
    """Match published-history admission: today's completed bar is usable after 15:00."""
    local = at.astimezone(ZoneInfo("Asia/Shanghai"))
    today = local.date().isoformat()
    return tuple(bar for bar in bars if bar.trade_date < today or (bar.trade_date == today and local.hour >= 15))


__all__ = [
    "ModelFeatureRequirements",
    "FixedReferences",
    "FactorInputs",
    "ReadReferences",
    "LoadFactorInputs",
    "AttachModelIndustries",
    "HistoryAtCut",
]
