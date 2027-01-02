"""Bind startup work to the selected run mode and fixed market inputs."""

from __future__ import annotations

from collections.abc import Callable
from functools import partial

from trader.infra.clock.shanghai import InShanghaiTime
from trader.infra.initialization import InitializeIfAvailable
from trader.infra.settings import RuntimeSettings
from trader.recommendation.application.runtime.run_scope import RecommendationRunScope
from trader.recommendation.infra.market_data.company_eligibility import CompanyEligibility
from trader.recommendation.infra.market_data.market_feature_service import MarketFeatureService
from trader.recommendation.infra.market_data.published_input_preloader import PublishedInputPreloader
from trader.recommendation.infra.market_data.reference_initialization import InitializeMarketReferences
from trader.recommendation.infra.runtime.composition_inputs import (
    RuntimeBuildContext,
    RuntimeMarketInputs,
    RuntimePersistenceContext,
    RuntimePublicationContext,
    SharedRecommendationInputs,
)


def FixedCacheTtl(settings: RuntimeSettings, dataset: str) -> float:
    value = settings.market_data.cache_policy.datasets[dataset].refresh_ttl_seconds
    if value is None:
        raise ValueError(f"cache dataset {dataset} does not define a fixed TTL")
    return value


def PreloadProfileInputs(
    cancelled: Callable[[], bool], *, context: RuntimeBuildContext, market_data: MarketFeatureService,
    eligibility: CompanyEligibility, model_version: str, register_blacklist: bool,
) -> None:
    if cancelled():
        return
    market_data.references.require_for_preload()
    if cancelled():
        return
    eligibility.load_for_preload()
    if cancelled():
        return
    if register_blacklist:
        eligibility.record_manual_blacklist(
            context.strategy.hard_filters.blacklist_codes, context.now(), context.effective_config_version,
        )
    market_data.initialize_published_inputs(
        cancelled, model_version=model_version, config_version=context.effective_config_version,
    )


def RegisterProfileInputs(
    context: RuntimeBuildContext, market: RuntimeMarketInputs, shared_inputs: SharedRecommendationInputs | None,
    *, initialize_models: Callable[[Callable[[], bool]], None],
    observe_models: Callable[[Callable[[], bool]], None], model_version: str,
) -> PublishedInputPreloader:
    market_data = market.market_data
    initialize = partial(
        PreloadProfileInputs, context=context, market_data=market_data, eligibility=market.eligibility,
        model_version=model_version, register_blacklist=shared_inputs is None and context.owns_shared_runtime,
    )
    if shared_inputs is None:
        preloader = PublishedInputPreloader(market_data.history, initialize=initialize)
    else:
        preloader = shared_inputs.input_preloader
        preloader.register(market_data.history, initialize)
    preloader.register_startup_observer(initialize_models)
    for observe in (market_data.references.observe_publication, market_data.history.observe_publication,
                    market_data.research.observe_publication, observe_models):
        preloader.register_publication_observer(observe)
    return preloader


def StartupInitializers(
    context: RuntimeBuildContext, run_scope: RecommendationRunScope, market_data: MarketFeatureService,
    persistence: RuntimePersistenceContext, publication: RuntimePublicationContext, *, initialize_budget: bool,
) -> tuple[Callable[[], object], ...]:
    # Resolve the Shanghai date when the live operation actually runs, including
    # after a delayed calendar recovery. Both strategies must see the same date.
    def restore_formal_records() -> None:
        trade_date = InShanghaiTime(context.now()).date()
        publication.tomorrow_freezer.restore(trade_date)
        publication.d25_freezer.restore(trade_date)

    live: tuple[Callable[[], object], ...] = (
        persistence.sequence.initialize,
        persistence.records.initialize,
        partial(InitializeIfAvailable, publication.research_trace),
        partial(InitializeIfAvailable, persistence.outcomes),
        partial(InitializeMarketReferences, market_data),
        restore_formal_records,
    )
    initializers: tuple[Callable[[], object], ...] = (
        run_scope.initialize, *(partial(run_scope.run_live, initialize) for initialize in live),
    )
    if initialize_budget:
        return (*initializers, lambda: persistence.budget.initialize(context.now()))
    return initializers


__all__ = ["FixedCacheTtl", "PreloadProfileInputs", "RegisterProfileInputs", "StartupInitializers"]
