"""Market-data port coordinator composed from typed, state-owning components."""

from __future__ import annotations

import threading
from collections import deque
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import datetime

from trader.infra.serialization.canonical import ContentHash
from trader.recommendation.application.pipeline.static_market.static_market_cache import StaticMarketCache
from trader.recommendation.application.pipeline.static_market.static_pipeline import StaticMarketPipeline
from trader.recommendation.application.ports.eligibility import IssuerEligibilityPort
from trader.recommendation.application.ports.json_values import JsonObject
from trader.recommendation.application.ports.market_data import (
    FullMarketFeatureBatch,
    FullMarketQuotes,
    MarketDataDeadlineExceededError,
    MarketDataUnavailableError,
    MarketSnapshotMetadata,
    TargetedQuotes,
)
from trader.recommendation.application.runtime.round_inputs import ProfileRoundInputs
from trader.recommendation.application.runtime.schedule import FREEZE_TIME, SHANGHAI, ShanghaiNow
from trader.recommendation.domain.evidence.pipeline import SourceHealthState
from trader.recommendation.domain.market.eligibility import (
    EligibilityFactsFromQuote,
    IssuerEligibilityFact,
    QuoteStReasons,
)
from trader.recommendation.domain.market.models import (
    Board,
    FeatureSnapshot,
    LiveQuote,
    MarketQuote,
)
from trader.recommendation.domain.market.quote_freshness import IsProvisionalClose
from trader.recommendation.domain.market.refresh import IntradayRefreshResult
from trader.recommendation.domain.outcomes.models import (
    D25CloseEvidence,
    OutcomeBar,
    OutcomeTarget,
    TomorrowCloseEvidence,
)
from trader.recommendation.domain.publication.preview import PreviewContext
from trader.recommendation.infra.market_data.candidate_quote_cache import QuoteCache
from trader.recommendation.infra.market_data.intraday_loader import IntradayLoader
from trader.recommendation.infra.market_data.market_cache_identity import (
    NormalizeMarketCodes,
    SelectHistoryPopulationCodes,
)
from trader.recommendation.infra.market_data.market_data_health import MarketDataHealth
from trader.recommendation.infra.market_data.market_task_runner import MarketTaskRunner
from trader.recommendation.infra.market_data.published_company_research import PublishedCompanyResearch
from trader.recommendation.infra.market_data.published_history_cache import PublishedHistoryCache
from trader.recommendation.infra.market_data.published_references import PublishedReferences


@dataclass(frozen=True)
class MarketFeatureDependencies:
    quotes: QuoteCache
    history: PublishedHistoryCache
    research: PublishedCompanyResearch
    intraday: IntradayLoader
    references: PublishedReferences
    runner: MarketTaskRunner
    health: MarketDataHealth
    eligibility: IssuerEligibilityPort
    monotonic: Callable[[], float]
    static_pipeline: StaticMarketPipeline


class MarketFeatureService:
    def __init__(
        self,
        dependencies: MarketFeatureDependencies,
    ) -> None:
        self.quotes = dependencies.quotes
        self.history = dependencies.history
        self.research = dependencies.research
        self.intraday = dependencies.intraday
        self.references = dependencies.references
        self.runner = dependencies.runner
        self.health_reporter = dependencies.health
        self.eligibility = dependencies.eligibility
        self._eligibility_lock = threading.Lock()
        self._latest_market_quotes = FullMarketQuotes(())
        self._close_collected_at: datetime | None = None
        self._static_pipeline = dependencies.static_pipeline
        self._monotonic = dependencies.monotonic
        self._preview_context: PreviewContext | None = None

    def prepare_preview(self, context: PreviewContext | None) -> None:
        """Use one explicit market day throughout collection and feature qualification."""
        if context == self._preview_context:
            return
        self.quotes.prepare_preview(context)
        self.history.prepare_preview(context)
        self.intraday.prepare_preview(context)
        with self._eligibility_lock:
            self._latest_market_quotes = FullMarketQuotes(())
            self._close_collected_at = None
            self._preview_context = context

    @property
    def static_cache(self) -> StaticMarketCache:
        return self._static_pipeline.cache

    def reference_version(self) -> str:
        """Return the immutable reference epoch used by scoring caches."""

        return "reference:" + ContentHash(
            {
                **self.references.versions(),
                "qfq": self.history.input_identity,
                "company": self.research.input_identity,
                "config": self.runner.config_version,
            }
        )

    def initialize_published_inputs(
        self,
        cancelled: Callable[[], bool],
        *,
        model_version: str,
        config_version: str,
    ) -> None:
        if cancelled():
            return
        self.references.require_for_preload()
        self.quotes.gateway.update_reference_observations(self.references.security_observations())
        observed_at = self.runner.wall_clock()
        self._static_pipeline.initialize(self.references.static_reference(), observed_at)
        if cancelled():
            return
        _, history_codes, _, _ = self._static_pipeline.observe(observed_at)
        self.history.initialize(cancelled=cancelled, codes=history_codes)
        if cancelled() or self.history.status().maintenance_state in {"failed", "unavailable"}:
            return
        self.history.record_maintenance("loading", stage="reading_company_inputs")
        self.research.initialize(self.risk_universe_codes(observed_at), cancelled=cancelled)
        if cancelled():
            return
        # Binding opens the refresh gate only after every fixed input is ready.
        self.history.record_maintenance("loading", stage="binding_startup_inputs")
        self.history.bind_inputs(
            observed_at,
            versions={
                **self.references.versions(),
                "company": self.research.loaded_identity,
                "model": model_version,
            },
            config_version=config_version,
        )
        self.history.record_projection_observation()
        if self.history.status().maintenance_state == "loading":
            self.history.fail_history_projection("history_inputs_unavailable")
            self.history.record_projection_observation()

    def risk_universe_codes(self, observed_at: datetime) -> tuple[str, ...]:
        """Return the official non-ST research population without requiring quotes."""
        reference = self.references.static_reference().reference
        if reference is None:
            return ()
        codes = tuple(item.code for item in reference.records if not item.is_st)
        return self._eligible_codes(codes, observed_at)

    def _company_as_of(self, observed_at: datetime) -> datetime:
        """Bound production research before filtering, without backdating quote receipts."""
        if self._preview_context is not None:
            return observed_at
        local = ShanghaiNow(observed_at)
        return min(local, datetime.combine(local.date(), FREEZE_TIME, SHANGHAI))

    def fetch_market_features(
        self,
        observed_at: datetime,
        *,
        force: bool = False,
        deadline: datetime | None = None,
    ) -> Sequence[FeatureSnapshot]:
        return self.fetch_market_feature_batch(observed_at, force=force, deadline=deadline).features

    def fetch_market_feature_batch(
        self,
        observed_at: datetime,
        *,
        force: bool = False,
        deadline: datetime | None = None,
        round_inputs: ProfileRoundInputs | None = None,
    ) -> FullMarketFeatureBatch:
        if observed_at.tzinfo is None or observed_at.utcoffset() is None:
            raise ValueError("market observation time must be timezone aware")
        observed_at = observed_at.astimezone(SHANGHAI)

        def check_budget() -> None:
            if round_inputs is not None and round_inputs.inputs.cancelled():
                raise MarketDataDeadlineExceededError("market_feature_calculation_cancelled")

        check_budget()
        self.history.require_projection()
        reference_epoch = self.reference_version()
        with self._eligibility_lock:
            cached = self.quotes.cached_market_features(force=force or round_inputs is not None, reference_epoch=reference_epoch)
            cached_read = self._latest_market_quotes
        static_started = self._monotonic()
        eligibility_batch, eligible_codes, static_stages, filtered = self._static_pipeline.observe(
            observed_at, refresh_failed=self.references.status().failure is not None
        )
        self.quotes.gateway.record_local_latency("static_eligibility", self._elapsed_ms(static_started))
        if static_stages[0].source_health.state is SourceHealthState.DEGRADED:
            # Expired qualification must not replace the last market cut with an empty one.
            raise MarketDataUnavailableError("static_reference_degraded")
        if cached is not None:
            quotes = cached_read.quotes
            started = self._monotonic()
            current_codes = frozenset(self._eligible_codes(tuple(quote.code for quote in quotes), observed_at))
            eligible_quotes = tuple(
                quote for quote in quotes if quote.code in current_codes and not QuoteStReasons(quote)
            )
            cached_codes = tuple(quote.code for quote in eligible_quotes)
            cached_action_restrictions: dict[str, set[str]] = {}
            research = self.research.cached(
                cached_codes,
                include_structured=True,
                action_restrictions=cached_action_restrictions,
                as_of=self._company_as_of(observed_at),
            )
            features = (
                self.quotes.build_market_features(
                    eligible_quotes,
                    self.history.cached(
                        cached_codes,
                        observed_at=observed_at,
                        action_restrictions=cached_action_restrictions,
                    ),
                    observed_at,
                    research_observations=research,
                    action_restrictions=cached_action_restrictions,
                    check_budget=check_budget if round_inputs is not None else None,
                    round_factors=round_inputs.inputs.factors if round_inputs is not None else None,
                )
                if research
                else tuple(feature for feature in cached if feature.quote.code in current_codes)
            )
            features = self._apply_issuer_risk_facts(features, observed_at)
            dynamic = self._static_pipeline.dynamic_snapshot(
                filtered,
                features,
                as_of=max(observed_at, self.runner.wall_clock().astimezone(SHANGHAI)),
                latency_ms=self._elapsed_ms(started),
                collection=cached_read,
            )
            dynamic = replace(
                dynamic,
                snapshot=replace(dynamic.snapshot, operation_durations=(("cache_reuse", dynamic.snapshot.latency_ms),)),
            )
            return FullMarketFeatureBatch(
                features, eligibility_batch, static_stages, dynamic,
                raw_quotes=quotes, used_fallback=cached_read.used_fallback,
                issuer_exclusions=tuple(self.eligibility.view(observed_at).reasons.items()),
            )
        acquisition_started = self._monotonic()

        def fetch_market(_codes: tuple[str, ...]) -> FullMarketQuotes:
            if not self._eligible_codes(tuple(eligible_codes), observed_at):
                return FullMarketQuotes(())
            return self.runner.run_data_task_until(
                deadline,
                False,
                self.quotes.gateway.fetch_market,
                observed_at=observed_at,
                force=force,
                deadline=deadline,
                cancelled=round_inputs.inputs.cancelled if round_inputs is not None else None,
            )

        collection = (
            round_inputs.inputs.market.collect(round_inputs.profile, (), fetch_market)
            if round_inputs is not None else fetch_market(())
        )
        collection_ms = self._elapsed_ms(acquisition_started)
        collected_at = self.runner.wall_clock()
        raw_quotes = collection.quotes
        self._record_quote_eligibility(tuple(quote for quote in raw_quotes if quote.code in eligible_codes), observed_at)
        current_codes = frozenset(self._eligible_codes(tuple(quote.code for quote in raw_quotes), observed_at))
        quotes = tuple(
            quote for quote in raw_quotes if quote.code in current_codes and not QuoteStReasons(quote)
        )
        if self._preview_context is None and observed_at.time() >= FREEZE_TIME:
            # The merge can omit an expired security entirely on a cold start.
            # A peer's valid close does not establish coverage of that security.
            missing = set(eligible_codes).difference(
                row.code for row in raw_quotes if row.price is not None or row.is_suspended or QuoteStReasons(row)
            )
            if missing:
                snapshot = self.quotes.gateway.canonical_snapshot()
                if snapshot is not None and any(
                    reason == "freshness_expired" and key.partition(".")[0] in missing
                    for key, reason in snapshot.missing_reasons.items()
                ):
                    raise MarketDataUnavailableError("market_close_quote_expired")
            if any(IsProvisionalClose(quote, observed_at) for quote in quotes):
                raise MarketDataUnavailableError("market_close_quote_provisional")
        assembly_started = self._monotonic()
        history_codes = SelectHistoryPopulationCodes(quotes)
        action_restrictions: dict[str, set[str]] = {}
        histories = self.history.load(
            history_codes,
            action_restrictions=action_restrictions,
            observed_at=observed_at,
        )
        self.quotes.gateway.record_local_latency("history_load", self._elapsed_ms(assembly_started))
        self.runner.ensure_before_deadline(deadline)
        feature_started = self._monotonic()
        research = self.research.cached(
            history_codes,
            include_structured=True,
            action_restrictions=action_restrictions,
            as_of=self._company_as_of(observed_at),
        )
        self.quotes.gateway.record_local_latency("market_research_lookup", self._elapsed_ms(feature_started))
        features = self._apply_issuer_risk_facts(
            self.quotes.build_market_features(
                quotes,
                histories,
                observed_at,
                collected_at=collected_at,
                research_observations=research,
                action_restrictions=action_restrictions,
                check_budget=check_budget if round_inputs is not None else None,
                round_factors=round_inputs.inputs.factors if round_inputs is not None else None,
            ),
            observed_at,
        )
        self.quotes.gateway.record_local_latency("feature_build", self._elapsed_ms(feature_started))
        self.runner.ensure_before_deadline(deadline)
        check_budget()
        self.history.update_coverage(history_codes, tuple(quote.data_version for quote in quotes))
        with self._eligibility_lock:
            check_budget()
            if self.reference_version() != reference_epoch:
                raise MarketDataUnavailableError("reference_changed_during_market_refresh")
            published = self.quotes.publish_market_features(features, reference_epoch=reference_epoch)
            self._latest_market_quotes = collection
            self._close_collected_at = (
                collected_at if force and self._preview_context is None and observed_at.time() >= FREEZE_TIME else None
            )
        dynamic = self._static_pipeline.dynamic_snapshot(
            filtered,
            tuple(published),
            as_of=max(observed_at, self.runner.wall_clock().astimezone(SHANGHAI)),
            latency_ms=collection_ms + self._elapsed_ms(assembly_started),
            collection=collection,
        )
        dynamic = replace(
            dynamic,
            snapshot=replace(
                dynamic.snapshot,
                operation_durations=(
                    ("acquisition", collection_ms),
                    ("feature_assembly", (dynamic.snapshot.latency_ms or 0) - collection_ms),
                ),
            ),
        )
        return FullMarketFeatureBatch(
            tuple(published), eligibility_batch, static_stages, dynamic,
            raw_quotes=raw_quotes, used_fallback=collection.used_fallback,
            issuer_exclusions=tuple(self.eligibility.view(observed_at).reasons.items()),
        )

    def _elapsed_ms(self, started: float) -> int:
        return max(0, int((self._monotonic() - started) * 1000))

    def fetch_candidate_features(
        self,
        codes: Sequence[str],
        observed_at: datetime,
        *,
        include_intraday_tail: bool = False,
        include_structured_research: bool = False,
    ) -> Sequence[FeatureSnapshot]:
        normalized = self._eligible_codes(codes, observed_at)
        if not normalized:
            return ()
        self.refresh_candidate_quotes(normalized, observed_at)
        normalized = self._eligible_codes(normalized, observed_at)
        if not normalized:
            return ()
        action_restrictions: dict[str, set[str]] = {}
        research = self.research.load(
            normalized,
            self._company_as_of(observed_at),
            include_structured=include_structured_research,
            action_restrictions=action_restrictions,
        )
        quotes = self.quotes.candidate_snapshot(normalized)
        if {quote.code for quote in quotes} != set(normalized):
            self.fetch_market_features(observed_at)
            normalized = self._eligible_codes(normalized, observed_at)
            if not normalized:
                return ()
            quotes = self.quotes.candidate_snapshot(normalized)
        histories = self.history.load(normalized, observed_at=observed_at, action_restrictions=action_restrictions)
        intraday = (
            self.intraday.load(
                _board_fair_codes(normalized, quotes),
                observed_at,
                action_restrictions=action_restrictions,
            )
            if include_intraday_tail
            else None
        )
        features = self._apply_issuer_risk_facts(
            self.quotes.build_candidate_features(
                quotes,
                histories,
                observed_at,
                collected_at=self.runner.wall_clock(),
                research_observations=research,
                intraday_minutes=intraday,
                action_restrictions=action_restrictions,
            ),
            observed_at,
        )
        if include_intraday_tail:
            self.intraday.record_feature_coverage(normalized, features)
        return features

    def refresh_candidate_quotes(
        self,
        codes: Sequence[str],
        observed_at: datetime,
        *,
        force: bool = False,
        deadline: datetime | None = None,
        round_inputs: ProfileRoundInputs | None = None,
    ) -> Sequence[FeatureSnapshot]:
        normalized = self._eligible_codes(codes, observed_at)

        def fetch_candidates(requested: tuple[str, ...]) -> tuple[MarketQuote, ...]:
            requested = self._eligible_codes(requested, observed_at)
            if not requested:
                return ()
            return tuple(
                self.runner.run_data_task_until(
                    deadline,
                    True,
                    self.quotes.gateway.fetch_candidates,
                    requested,
                    observed_at=observed_at,
                    force=force,
                    deadline=deadline,
                    cancelled=round_inputs.inputs.cancelled if round_inputs is not None else None,
                    record_exclusions=self._record_quote_eligibility,
                )
            )

        shared = (
            round_inputs.inputs.candidates.collect(round_inputs.profile, normalized, fetch_candidates)
            if round_inputs is not None else fetch_candidates(normalized)
        )
        requested_codes = frozenset(normalized)
        fetched = tuple(quote for quote in shared if quote.code in requested_codes)
        self.runner.ensure_before_deadline(deadline)
        collected_at = self.runner.wall_clock()
        self._record_quote_eligibility(fetched, observed_at)
        self.quotes.update_candidate_quotes(fetched, candidate_cycle=observed_at)
        normalized = self._eligible_codes(normalized, observed_at)
        if not normalized:
            return ()
        resolved = self.quotes.candidate_snapshot(normalized)
        action_restrictions: dict[str, set[str]] = {}
        return self.quotes.build_candidate_features(
            resolved,
            self.history.load(
                normalized,
                observed_at=observed_at,
                action_restrictions=action_restrictions,
            ),
            observed_at,
            collected_at=collected_at,
            round_factors=round_inputs.inputs.candidate_factors if round_inputs is not None else None,
            research_observations=self.research.cached(
                normalized,
                include_structured=True,
                action_restrictions=action_restrictions,
                as_of=self._company_as_of(observed_at),
            ),
            intraday_minutes=None,
            action_restrictions=action_restrictions,
        )

    def refresh_topk_quotes(
        self,
        codes: Sequence[str],
        observed_at: datetime,
        *,
        force: bool = False,
        deadline: datetime | None = None,
    ) -> Sequence[FeatureSnapshot]:
        normalized = self._eligible_codes(codes, observed_at)
        if not normalized:
            return ()
        fetched = tuple(
            self.runner.run_data_task_until(
                deadline,
                True,
                self.quotes.gateway.fetch_topk_quotes,
                normalized,
                observed_at=observed_at,
                force=force,
                deadline=deadline,
                record_exclusions=self._record_quote_eligibility,
            )
        )
        requested_codes = frozenset(normalized)
        fetched = tuple(quote for quote in fetched if quote.code in requested_codes)
        collected_at = self.runner.wall_clock()
        self._record_quote_eligibility(fetched, observed_at)
        self.quotes.update_candidate_quotes(fetched)
        normalized = self._eligible_codes(normalized, observed_at)
        if not normalized:
            return ()
        resolved = self.quotes.candidate_snapshot(normalized)
        action_restrictions: dict[str, set[str]] = {}
        return self.quotes.build_candidate_features(
            resolved,
            self.history.cached(
                normalized,
                observed_at=observed_at,
                fresh_only=True,
                action_restrictions=action_restrictions,
            ),
            observed_at,
            collected_at=collected_at,
            research_observations=self.research.cached(
                normalized,
                include_structured=False,
                action_restrictions=action_restrictions,
                as_of=self._company_as_of(observed_at),
            ),
            intraday_minutes=None,
            action_restrictions=action_restrictions,
        )

    def refresh_long_quotes(
        self,
        codes: Sequence[str],
        observed_at: datetime,
        *,
        force: bool = False,
        deadline: datetime | None = None,
        preview_context: PreviewContext | None = None,
    ) -> TargetedQuotes:
        normalized = NormalizeMarketCodes(codes)
        if not normalized:
            return TargetedQuotes(())
        return self.quotes.gateway.fetch_long_quotes(
            normalized,
            observed_at=observed_at,
            force=force,
            deadline=deadline,
            preview_context=preview_context,
        )

    def refresh_industry_heat(self, observed_at: datetime) -> Sequence[FeatureSnapshot]:
        self.history.require_projection()
        # Every accepted full-market build already computes industry statistics
        # over that same population. Reading it preserves research, source age and
        # expiry, and cannot overwrite a newer market publication after a race.
        features = self.quotes.market_features()
        eligible = set(self._eligible_codes(tuple(feature.quote.code for feature in features), observed_at))
        return tuple(feature for feature in features if feature.quote.code in eligible)

    def refresh_intraday_tail(
        self, codes: Sequence[str], observed_at: datetime, *, deadline: datetime | None = None,
        round_inputs: ProfileRoundInputs | None = None,
    ) -> IntradayRefreshResult:
        eligible = self._eligible_codes(codes, observed_at)

        def refresh_union(union: tuple[str, ...]) -> IntradayRefreshResult:
            reference = self.references.reference()
            boards = (
                {item.code: Board(item.board) for item in reference.official_universe}
                if reference is not None else {}
            )
            return self.intraday.refresh(
                union, observed_at, boards=boards, deadline=deadline,
                cancelled=round_inputs.inputs.cancelled if round_inputs is not None else None,
            )

        if round_inputs is None:
            return refresh_union(eligible)
        shared = round_inputs.inputs.minutes.collect(round_inputs.profile, eligible, refresh_union)
        requested = frozenset(eligible)
        return replace(shared, inputs=tuple(item for item in shared.inputs if item.code in requested))

    def prepare_scoring_features(
        self,
        features: tuple[FeatureSnapshot, ...],
        observed_at: datetime,
        *,
        include_intraday_tail: bool,
    ) -> tuple[FeatureSnapshot, ...]:
        """Use the accepted quote cut; only minute signals and current issuer vetoes vary."""
        self._record_quote_eligibility(tuple(feature.quote for feature in features), observed_at)
        eligible = frozenset(self._admitted_codes(tuple(feature.quote.code for feature in features), observed_at))
        features = tuple(
            feature for feature in features if feature.quote.code in eligible and not QuoteStReasons(feature.quote)
        )
        if include_intraday_tail and features:
            codes = tuple(feature.quote.code for feature in features)
            restrictions: dict[str, set[str]] = {}
            started = self._monotonic()
            minutes = self.intraday.cached(codes, action_restrictions=restrictions, observed_at=observed_at)
            features = self.quotes.with_intraday_features(features, minutes, observed_at, restrictions)
            self.intraday.record_feature_coverage(codes, features)
            self.quotes.gateway.record_local_latency("candidate_intraday_assembly", self._elapsed_ms(started))
        return self._apply_issuer_risk_facts(features, observed_at)

    def read_candidate_features(
        self,
        codes: Sequence[str],
        observed_at: datetime,
        *,
        include_intraday_tail: bool = False,
        include_structured_research: bool = False,
        observe_quotes: Callable[[tuple[MarketQuote, ...]], None] | None = None,
    ) -> Sequence[FeatureSnapshot]:
        normalized = self._eligible_codes(codes, observed_at)
        if not normalized:
            return ()
        action_restrictions: dict[str, set[str]] = {}
        started = self._monotonic()
        histories = self.history.cached(
            normalized,
            observed_at=observed_at,
            fresh_only=True,
            action_restrictions=action_restrictions,
        )
        self.quotes.gateway.record_local_latency("candidate_history_lookup", self._elapsed_ms(started))
        started = self._monotonic()
        research = self.research.cached(
            normalized,
            include_structured=include_structured_research,
            action_restrictions=action_restrictions,
            as_of=self._company_as_of(observed_at),
        )
        self.quotes.gateway.record_local_latency("candidate_research_lookup", self._elapsed_ms(started))
        started = self._monotonic()
        intraday = (
            self.intraday.cached(normalized, action_restrictions=action_restrictions, observed_at=observed_at)
            if include_intraday_tail
            else None
        )
        if include_intraday_tail:
            self.quotes.gateway.record_local_latency("candidate_intraday_lookup", self._elapsed_ms(started))
        started = self._monotonic()
        # A close rebuild reuses the original collection. Reading the cache later
        # cannot extend the receipt window for the price anchor.
        with self._eligibility_lock:
            snapshot = self.quotes.candidate_snapshot(normalized)
            collected_at = self._close_collected_at if ShanghaiNow(observed_at).time() >= FREEZE_TIME else None
        if observe_quotes is not None:
            observe_quotes(snapshot)
        features = self.quotes.build_candidate_features(
            snapshot,
            histories,
            observed_at,
            collected_at=collected_at,
            research_observations=research,
            intraday_minutes=intraday,
            action_restrictions=action_restrictions,
        )
        self.quotes.gateway.record_local_latency("candidate_feature_build", self._elapsed_ms(started))
        started = self._monotonic()
        features = self._apply_issuer_risk_facts(features, observed_at)
        self.quotes.gateway.record_local_latency("candidate_issuer_risk", self._elapsed_ms(started))
        if include_intraday_tail:
            self.intraday.record_feature_coverage(normalized, features)
        return features

    def _eligible_codes(self, codes: Sequence[str], observed_at: datetime) -> tuple[str, ...]:
        normalized = self._admitted_codes(codes, observed_at)
        requested = frozenset(normalized)
        if not normalized:
            return ()
        quotes = self.quotes.candidate_snapshot(normalized)
        with self._eligibility_lock:
            market_quotes = self._latest_market_quotes.quotes
        observed_st = {
            quote.code for quote in (*quotes, *market_quotes) if quote.code in requested and QuoteStReasons(quote)
        }
        return tuple(code for code in normalized if code not in observed_st)

    def _admitted_codes(self, codes: Sequence[str], observed_at: datetime) -> tuple[str, ...]:
        normalized = NormalizeMarketCodes(codes)
        _, qualified, stages, _ = self._static_pipeline.observe(observed_at)
        if stages[0].source_health.state is not SourceHealthState.READY:
            return ()
        excluded = self.eligibility.view(observed_at).st_excluded_codes
        return tuple(code for code in normalized if code in qualified and code not in excluded)

    def _apply_issuer_risk_facts(
        self,
        features: Sequence[FeatureSnapshot],
        observed_at: datetime,
    ) -> tuple[FeatureSnapshot, ...]:
        self._record_quote_eligibility(tuple(feature.quote for feature in features), observed_at)
        reasons = self.eligibility.view(observed_at).reasons
        return tuple(
            replace(
                feature,
                quote=replace(
                    feature.quote,
                    execution_restrictions=tuple(
                        dict.fromkeys(
                            (*feature.quote.execution_restrictions, f"issuer_risk:{reasons[feature.quote.code].value}")
                        )
                    ),
                ),
            )
            if feature.quote.code in reasons
            else feature
            for feature in features
        )

    def _record_eligibility(self, facts: Sequence[IssuerEligibilityFact]) -> None:
        try:
            self.eligibility.record(facts)
        except RuntimeError:
            return

    def _record_quote_eligibility(self, quotes: Sequence[MarketQuote], observed_at: datetime) -> None:
        known = self.eligibility.view(observed_at).known_reasons
        facts = tuple(
            fact
            for quote in quotes
            for fact in EligibilityFactsFromQuote(quote, observed_at=observed_at)
            if (fact.code, fact.reason) not in known
        )
        self._record_eligibility(facts)

    def current_quotes(self, codes: Sequence[str]) -> Mapping[str, LiveQuote]:
        normalized = NormalizeMarketCodes(codes)
        return self.quotes.current_quotes(normalized)

    def read_outcome_bars(
        self,
        codes: Sequence[str],
        observed_at: datetime,
    ) -> Mapping[str, tuple[OutcomeBar, ...]]:
        return self.history.read_outcome_bars(NormalizeMarketCodes(codes), observed_at)

    def read_tomorrow_close_evidence(
        self, targets: Sequence[OutcomeTarget], observed_at: datetime
    ) -> tuple[TomorrowCloseEvidence, ...]:
        return self.history.read_tomorrow_close_evidence(targets, observed_at)

    def read_d25_close_evidence(
        self, targets: Sequence[OutcomeTarget], observed_at: datetime
    ) -> tuple[D25CloseEvidence, ...]:
        return self.history.read_d25_close_evidence(targets, observed_at)

    def health(self) -> JsonObject:
        return self.health_reporter.health()

    def snapshot_metadata(self, codes: Sequence[str] | None = None) -> MarketSnapshotMetadata:
        return self.health_reporter.snapshot_metadata(codes)


def _board_fair_codes(codes: Sequence[str], quotes: Sequence[MarketQuote]) -> tuple[str, ...]:
    by_code = {quote.code: quote for quote in quotes}
    board_order = (Board.MAIN, Board.CHINEXT, Board.STAR)
    queues = {
        board: deque(code for code in codes if by_code.get(code) is not None and by_code[code].board is board)
        for board in board_order
    }
    trailing = [code for code in codes if code not in by_code or by_code[code].board is Board.UNSUPPORTED]
    ordered: list[str] = []
    while any(queues.values()):
        for board in board_order:
            if queues[board]:
                ordered.append(queues[board].popleft())
    return tuple((*ordered, *trailing))


__all__ = ["MarketFeatureService"]
