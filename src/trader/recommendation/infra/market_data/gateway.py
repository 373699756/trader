"""Parallel market-source collection, deterministic merge and source health."""

from __future__ import annotations

import threading
import time
import math
from bisect import bisect_left, bisect_right
from collections.abc import Callable, Mapping, Sequence
from concurrent.futures import TimeoutError as FutureTimeoutError
from concurrent.futures import wait
from dataclasses import dataclass, replace
from datetime import date, datetime, timezone
from typing import Literal, TypedDict

from polars.exceptions import PolarsError
from typing_extensions import Unpack

from trader.infra.cache_contracts import BoundedCache
from trader.infra.cancellation import CancellationEvent
from trader.infra.market_data.observations import SourceObservation
from trader.infra.market_data.references.security_references import SecurityReferenceObservations
from trader.infra.market_data.source_identity import SourceName
from trader.infra.workers import BoundedExecutor
from trader.recommendation.application.pipeline.data_source.input_identity import InputVersionClock
from trader.recommendation.application.ports.market_data import (
    MarketDataDeadlineExceededError,
    MarketDataFailedError,
    MarketDataNoDataError,
    MarketDataUnavailableError,
)
from trader.recommendation.application.runtime.latency import LatencyWaterfall
from trader.recommendation.application.runtime.schedule import PhaseAt, ShanghaiNow
from trader.recommendation.application.runtime.source_lanes import SourceLaneScheduler, SourceRequestSupersededError
from trader.recommendation.domain.market.eligibility import QuoteStReasons
from trader.recommendation.domain.market.models import (
    CanonicalMarketSnapshot,
    MarketQuote,
)
from trader.recommendation.domain.market.quote_freshness import (
    DEFAULT_QUOTE_SESSION_TIMES, IsProvisionalClose, QuoteFreshnessAgeSeconds, QuoteSessionTimes, QuoteSnapshotTime,
)
from trader.recommendation.domain.publication.preview import PreviewContext
from trader.recommendation.infra.market_data.gateway_health import (
    MarketGatewayHealthStatus,
    MarketSourceHealthStatus,
    SecurityMasterHealthStatus,
)
from trader.recommendation.infra.market_data.gateway_runtime import (
    ClassifyMarketCacheError,
    MarketCircuitState,
    ElapsedMilliseconds,
    DescribeMarketRouteError,
    BuildMarketRouteOutcome,
    BuildObservationVersion,
    CalculateMarketLatencyPercentile,
    PreserveNewerQuotes,
    ShouldReplaceReference,
    MarketCollectionSingleFlight,
    BuildSourceDegradedReasons,
)
from trader.recommendation.infra.market_data.provider_ports import (
    CandidateQuoteSourcePort,
    FullMarketFetcher,
    FullMarketSourcePort,
)
from trader.recommendation.infra.market_data.source_coordinator import (
    MarketSourceCoordinator,
    MarketSourceDependencies,
    SourceLaneIdentityRequest,
    SourceObservationRequest,
)
from trader.recommendation.infra.market_data.vendor_routing import RouteOutcome
from trader.recommendation.infra.normalization.columnar import (
    ColumnarQuoteBatch,
    MarketChanges,
    NormalizedMarketChangeSet,
    TargetedMarketChanges,
)
from trader.recommendation.infra.normalization.merge import (
    MergeMarketObservations,
    MergeObservationLimits,
    OverlayCanonicalSnapshot,
)
from trader.recommendation.infra.normalization.merge_quote import RejectionReason

_TARGET_QUOTE_MAX_COMMIT_RESERVE_SECONDS = 0.2
_TARGET_QUOTE_MIN_TRANSPORT_TIMEOUT_SECONDS = 0.05
_QuoteExclusionRecorder = Callable[[tuple[MarketQuote, ...], datetime], None]


class _GatewayRequiredOptions(TypedDict):
    minimum_market_rows: int
    circuit_breaker_failures: int
    circuit_breaker_seconds: int


class _GatewayOptionalOptions(TypedDict, total=False):
    quote_sessions: QuoteSessionTimes
    worker_pool: BoundedExecutor | None
    source_lanes: SourceLaneScheduler | None
    cache: BoundedCache[object] | None
    source_contracts: Mapping[str, str] | None
    config_version: str
    monotonic: Callable[[], float]
    wall_clock: Callable[[], datetime]
    latency: LatencyWaterfall
    full_market_primary_timeout_seconds: float
    listing_open_dates: Callable[[], Sequence[date]]
    full_market_fetchers: Mapping[str, FullMarketFetcher]
    recovery_probes: Mapping[str, Callable[[], None]]


class _GatewayOptions(_GatewayRequiredOptions, _GatewayOptionalOptions):
    pass


@dataclass(frozen=True)
class _TargetQuoteRequest:
    codes: Sequence[str]
    requested_at: datetime
    force: bool
    deadline: datetime | None
    isolated: bool = False
    dataset: str = "candidate_quotes"
    lane: str = "tencent"
    urgent: bool = False
    max_observation_age_seconds: float | None = None
    preview_context: PreviewContext | None = None
    cancelled: Callable[[], bool] | None = None
    record_exclusions: _QuoteExclusionRecorder | None = None


class MarketDataGateway:
    def __init__(
        self,
        tencent_market: FullMarketSourcePort,
        sina: FullMarketSourcePort,
        tencent: CandidateQuoteSourcePort,
        **options: Unpack[_GatewayOptions],
    ) -> None:
        self._versions = InputVersionClock()
        self._quote_sessions = options.get("quote_sessions", DEFAULT_QUOTE_SESSION_TIMES)
        self._tencent_market = tencent_market
        self._sina = sina
        self._tencent = tencent
        self._minimum_market_rows = options["minimum_market_rows"]
        self._failure_limit = options["circuit_breaker_failures"]
        self._breaker_seconds = options["circuit_breaker_seconds"]
        self._worker_pool = options.get("worker_pool")
        self._source_lanes = options.get("source_lanes")
        self._cache = options.get("cache")
        self._source_contracts = dict(
            options.get("source_contracts")
            or {
                "tencent_market": "tencent-market-component",
                "sina": "sina-component",
                "tencent": "tencent-component",
            }
        )
        self._source_contracts.setdefault(
            "tencent_long",
            self._source_contracts.get("tencent", "tencent-component"),
        )
        self._source_contracts.setdefault(
            "tencent_market",
            self._source_contracts.get("tencent", "tencent-component"),
        )
        self._config_version = options.get("config_version", "component-default")
        self._monotonic = options.get("monotonic", time.monotonic)
        self._wall_clock = options.get("wall_clock", lambda: datetime.now(timezone.utc))
        self._latency = options.get("latency") or LatencyWaterfall(monotonic=self._monotonic)
        self._market_flight: MarketCollectionSingleFlight[Sequence[MarketQuote]] = MarketCollectionSingleFlight()
        self._candidate_fetch_lock = threading.Lock()
        self._state_lock = threading.Lock()
        self._states = {
            "tencent_market": MarketCircuitState(),
            "sina": MarketCircuitState(),
            "tencent": MarketCircuitState(),
            "tencent_long": MarketCircuitState(),
        }
        self._recovery_probes = dict(options.get("recovery_probes", {}))
        self._latest_by_code: dict[str, MarketQuote] = {}
        self._latest_observations: dict[str, dict[str, SourceObservation]] = {}
        self._reference_observations: dict[str, SourceObservation] = {}
        self._calendar_open_dates: set[date] = set()
        self._calendar_open_dates_sorted: tuple[date, ...] = ()
        self._listing_open_dates = options.get("listing_open_dates")
        self._listing_open_dates_retry_at = 0.0
        self._latest_snapshot: CanonicalMarketSnapshot | None = None
        self._preview_context: PreviewContext | None = None
        self._latest_batch: ColumnarQuoteBatch | None = None
        self._latest_changes = NormalizedMarketChangeSet("", (), (), ())
        self._latest_source = "unavailable"
        self._last_route_outcome: RouteOutcome | None = None
        self._merge_count = 0
        self._conflict_count = 0
        self._sources = MarketSourceCoordinator(
            MarketSourceDependencies(
                tencent_market=tencent_market,
                sina=sina,
                minimum_market_rows=self._minimum_market_rows,
                worker_pool=self._worker_pool,
                source_lanes=self._source_lanes,
                cache=self._cache,
                source_contracts=self._source_contracts,
                config_version=self._config_version,

                monotonic=self._monotonic,
                wall_clock=self._wall_clock,
                full_market_primary_timeout_seconds=options.get("full_market_primary_timeout_seconds", 12.0),
                full_market_observation_sink=self._promote_full_market_security_references,
                full_market_fetchers=options.get("full_market_fetchers"),
            ),
            self,
        )

    def _promote_full_market_security_references(
        self,
        observations: Sequence[SourceObservation],
    ) -> None:
        references = SecurityReferenceObservations(observations)
        if not references:
            return
        self.update_reference_observations(references)

    def prepare_preview(self, context: PreviewContext | None) -> None:
        """Bind explicit collection eligibility without altering supplier timestamps."""
        with self._state_lock:
            if context != self._preview_context:
                self._latest_snapshot = None
                self._latest_batch = None
                self._latest_changes = NormalizedMarketChangeSet("", (), (), ())
                self._latest_by_code.clear()
                self._latest_observations.clear()
                self._preview_context = context

    def fetch_market(
        self,
        *,
        observed_at: datetime | None = None,
        force: bool = False,
        deadline: datetime | None = None,
        cancelled: Callable[[], bool] | None = None,
    ) -> Sequence[MarketQuote]:
        requested_at = observed_at or self._wall_clock()
        trace_id = self._versions.advance("full_market")
        self._latency.plan(trace_id, "full_market")
        self._latency.enter(trace_id)
        try:
            result = self._market_flight.run(
                lambda: self._fetch_market_once(
                    requested_at,
                    force=force,
                    deadline=deadline,
                    cancelled=cancelled,
                    max_observation_age_seconds=300.0 if observed_at is not None else None,
                ),
                key=(ShanghaiNow(requested_at).date(), PhaseAt(
                    ShanghaiNow(requested_at), is_trading_day=True, sessions=self._quote_sessions,
                ), force),
                timeout=max(0.0, (deadline - self._wall_clock()).total_seconds()) if deadline is not None else None,
            )
            if deadline is not None and self._wall_clock() >= deadline:
                raise MarketDataDeadlineExceededError("market data deadline exceeded while joining shared collection")
        except MarketDataDeadlineExceededError:
            self._latency.finish(trace_id, outcome="timeout")
            raise
        except SourceRequestSupersededError:
            self._latency.finish(trace_id, outcome="superseded")
            raise
        except BaseException:
            self._latency.finish(trace_id, outcome="failed")
            raise
        self._latency.finish(trace_id, outcome="success")
        return result

    def _fetch_market_once(
        self,
        observed_at: datetime,
        *,
        force: bool,
        deadline: datetime | None,
        max_observation_age_seconds: float | None = None,
        cancelled: Callable[[], bool] | None = None,
    ) -> Sequence[MarketQuote]:
        cached = self._fixed_session_quotes(None, observed_at, force=force, cancelled=cancelled)
        if cached is not None:
            return cached
        results = self._sources.fetch_market_sources(
            observed_at, force=force or self._preview_context is not None, deadline=deadline, cancelled=cancelled,
        )
        _require_current_round(cancelled)
        successes = tuple(result for result in results if result.status == "success")
        outcome = BuildMarketRouteOutcome(results)
        completed_at = max(observed_at, self._wall_clock())
        if deadline is not None and completed_at >= deadline:
            with self._state_lock:
                self._last_route_outcome = outcome
            raise MarketDataDeadlineExceededError("market data deadline exceeded before canonical merge")
        if not successes:
            with self._state_lock:
                self._last_route_outcome = outcome
                cached = tuple(self._latest_by_code.values())
                if self._latest_snapshot is not None:
                    self._latest_snapshot = _with_snapshot_degradation(
                        self._latest_snapshot,
                        {
                            *BuildSourceDegradedReasons(results),
                            "all_sources_failed:last_valid_snapshot",
                        },
                    )
            if cached:
                return cached
            raise MarketDataUnavailableError("market data unavailable: " + DescribeMarketRouteError(results))
        observations = tuple(observation for result in successes for observation in result.observations)
        if self._preview_context is not None and not any(
            self._preview_context.accepts_quote(observation.source_time, completed_at)
            for observation in observations
        ):
            with self._state_lock:
                self._last_route_outcome = outcome
            raise MarketDataUnavailableError("preview_close_quotes_unavailable")
        observed_codes = {observation.subject_key for observation in observations}
        security_references = SecurityReferenceObservations(observations)
        with self._state_lock:
            previous = self._latest_snapshot
            _require_current_round(cancelled)
            self._remember_observations_locked(observations, completed_at)
            self._update_reference_observations_locked(security_references)
            references = tuple(
                observation for code, observation in self._reference_observations.items() if code in observed_codes
            )
        merge_started = self._monotonic()
        snapshot = MergeMarketObservations(
            (*observations, *references),
            observed_at=completed_at,
            merge_epoch=self._versions.advance("market"),
            previous=previous,
            limits=MergeObservationLimits(
                max_age_seconds=max_observation_age_seconds, preview_context=self._preview_context,
                quote_sessions=self._quote_sessions,
            ),
        )
        self.record_local_latency("merge", ElapsedMilliseconds(merge_started, self._monotonic()))
        snapshot = _with_snapshot_degradation(snapshot, BuildSourceDegradedReasons(results))
        commit_started = self._monotonic()
        # Serialize the local commit with targeted overlays. Retrying the whole
        # columnar projection on every overlay can starve full-market publication.
        with self._state_lock:
            latest = self._latest_snapshot
            _require_current_round(cancelled)
            commit_snapshot = PreserveNewerQuotes(
                snapshot, latest, merge_epoch=self._versions.advance("market_commit")
            )
            commit_snapshot, columnar = _try_columnar_snapshot(
                commit_snapshot,
                config_version=self._config_version,

            )
            self._latest_snapshot = commit_snapshot
            if columnar is None:
                self._latest_changes = _columnar_failure_changes(latest, commit_snapshot)
            else:
                self._latest_changes = MarketChanges(self._latest_batch, columnar)
                self._latest_batch = columnar
            self._latest_by_code = {quote.code: quote for quote in commit_snapshot.quotes}
            self._latest_source = "tencent+sina" if len(successes) == 2 else outcome.vendor
            self._last_route_outcome = outcome
            self._merge_count += 1
            self._conflict_count += len(commit_snapshot.conflicts)
            self.record_local_latency(
                "canonical_commit",
                ElapsedMilliseconds(commit_started, self._monotonic()),
            )
            return tuple(self._latest_by_code.values())

    def fetch_candidates(
        self,
        codes: Sequence[str],
        *,
        observed_at: datetime | None = None,
        force: bool = False,
        deadline: datetime | None = None,
        cancelled: Callable[[], bool] | None = None,
        record_exclusions: _QuoteExclusionRecorder | None = None,
    ) -> Sequence[MarketQuote]:
        if not codes:
            return ()
        request = _TargetQuoteRequest(
            codes,
            observed_at or self._wall_clock(),
            force,
            deadline,
            max_observation_age_seconds=300.0 if observed_at is not None else None,
            cancelled=cancelled,
            record_exclusions=record_exclusions,
        )
        trace_id = self._versions.advance("candidate_quotes")
        self._latency.plan(trace_id, "candidate_quotes")
        self._latency.enter(trace_id)
        try:
            if self._source_lanes is not None:
                result = self._fetch_candidates_once(request)
            else:
                with self._candidate_fetch_lock:
                    result = self._fetch_candidates_once(request)
        except MarketDataDeadlineExceededError:
            self._latency.finish(trace_id, outcome="timeout")
            raise
        except SourceRequestSupersededError:
            self._latency.finish(trace_id, outcome="superseded")
            raise
        except BaseException:
            self._latency.finish(trace_id, outcome="failed")
            raise
        self._latency.finish(trace_id, outcome="success")
        return result

    def fetch_topk_quotes(
        self,
        codes: Sequence[str],
        *,
        observed_at: datetime | None = None,
        force: bool = False,
        deadline: datetime | None = None,
        record_exclusions: _QuoteExclusionRecorder | None = None,
    ) -> Sequence[MarketQuote]:
        if not codes:
            return ()
        requested_at = observed_at or self._wall_clock()
        trace_id = self._versions.advance("topk_quotes")
        self._latency.plan(trace_id, "topk_quotes")
        self._latency.enter(trace_id)
        try:
            result = self._fetch_candidates_once(
                _TargetQuoteRequest(
                    codes,
                    requested_at,
                    force,
                    deadline,
                    dataset="topk_quotes",
                    lane="tencent_topk",
                    urgent=True,
                    max_observation_age_seconds=300.0 if observed_at is not None else None,
                    record_exclusions=record_exclusions,
                )
            )
        except BaseException:
            self._latency.finish(trace_id, outcome="failed")
            raise
        self._latency.finish(trace_id, outcome="success")
        return result

    def fetch_long_quotes(
        self,
        codes: Sequence[str],
        *,
        observed_at: datetime | None = None,
        force: bool = False,
        deadline: datetime | None = None,
        preview_context: PreviewContext | None = None,
    ) -> Sequence[MarketQuote]:
        """Fetch the long watchlist on its caller-owned isolated worker."""

        if not codes:
            return ()
        requested_at = observed_at or self._wall_clock()
        trace_id = self._versions.advance("long_quotes")
        self._latency.plan(trace_id, "long_quotes")
        self._latency.enter(trace_id)
        try:
            result = self._fetch_candidates_once(
                _TargetQuoteRequest(
                    codes,
                    requested_at,
                    force,
                    deadline,
                    isolated=True,
                    dataset="long_quotes",
                    max_observation_age_seconds=300.0 if observed_at is not None else None,
                    preview_context=preview_context,
                )
            )
        except MarketDataDeadlineExceededError:
            self._latency.finish(trace_id, outcome="timeout")
            raise
        except BaseException:
            self._latency.finish(trace_id, outcome="failed")
            raise
        self._latency.finish(trace_id, outcome="success")
        return result

    def _fetch_candidates_once(
        self,
        request: _TargetQuoteRequest,
    ) -> Sequence[MarketQuote]:
        codes = request.codes
        requested_at = request.requested_at
        deadline = request.deadline
        isolated = request.isolated
        cached = self._fixed_session_quotes(
            codes, requested_at, force=request.force,
            preview_context=request.preview_context, cancelled=request.cancelled,
        )
        if cached is not None:
            if deadline is not None and self._wall_clock() >= deadline:
                return self._retain_targeted_quotes(codes, "tencent:late", request.cancelled, isolated=isolated)
            return cached
        physical_source = "tencent_long" if isolated else "tencent"
        normalized_codes = tuple(sorted(set(codes)))
        requested_codes = frozenset(normalized_codes)
        try:
            observations = self._target_quote_observations(
                request,
                normalized_codes,
                physical_source=physical_source,
            )
        except FutureTimeoutError:
            _require_current_round(request.cancelled)
            return self._retain_targeted_quotes(codes, "tencent:late", request.cancelled, isolated=isolated)
        except SourceRequestSupersededError:
            _require_current_round(request.cancelled)
            return self._retain_targeted_quotes(codes, "tencent:superseded", request.cancelled, isolated=isolated)
        except Exception as exc:
            _require_current_round(request.cancelled)
            return self._retain_targeted_quotes(
                codes, f"tencent:{ClassifyMarketCacheError(exc)}", request.cancelled, isolated=isolated,
            )
        completed_at = max(requested_at, self._wall_clock())
        _require_current_round(request.cancelled)
        if deadline is not None and completed_at >= deadline:
            return self._retain_targeted_quotes(codes, "tencent:late", request.cancelled, isolated=isolated)
        with self._state_lock:
            references = tuple(
                observation
                for code, observation in self._reference_observations.items()
                if code in requested_codes
            )
        limits = MergeObservationLimits(
            targeted_codes=codes,
            max_age_seconds=request.max_observation_age_seconds,
            preview_context=request.preview_context if isolated else self._preview_context,
            quote_sessions=self._quote_sessions,
        )
        merge_started = self._monotonic()
        snapshot = MergeMarketObservations(
            (*observations, *references), observed_at=completed_at,
            merge_epoch=self._versions.advance("targeted"), limits=limits,
        )
        # A validated issuer warning remains evidence even if this response cannot replace the price.
        exclusions = tuple(
            quote for quote in snapshot.quotes if quote.code in requested_codes and QuoteStReasons(quote)
        ) if request.record_exclusions is not None else ()
        target_identities = {
            (item.subject_key, SourceName(item.source), item.source_time, item.received_at, item.data_version)
            for item in observations if _has_positive_target_price(item)
        }
        refreshed_codes = frozenset(
            quote.code for quote in snapshot.quotes
            if quote.code in requested_codes and quote.price is not None
            and math.isfinite(quote.price) and quote.price > 0.0
            and "market_data_degraded" not in quote.execution_restrictions
            and (quote.code, quote.source, quote.source_time, quote.received_time, quote.data_version) in target_identities
        )
        observations = tuple(observation for observation in observations if observation.subject_key in refreshed_codes)
        # Only this response's accepted price observations own the new cut.
        # Failed codes retain their exact prior quote during the atomic commit;
        # old realtime observations cannot supply a successful directed result.
        snapshot = replace(
            snapshot,
            quotes=tuple(quote for quote in snapshot.quotes if quote.code in refreshed_codes),
            field_sources={code: fields for code, fields in snapshot.field_sources.items() if code in refreshed_codes},
        )
        self.record_local_latency("merge", ElapsedMilliseconds(merge_started, self._monotonic()))
        with self._state_lock:
            _require_current_round(request.cancelled)
            if deadline is not None and self._wall_clock() >= deadline:
                return self._retain_targeted_quotes_locked(codes, "tencent:late", isolated=isolated)
            prices = self._commit_candidate_snapshot_locked(
                observations, snapshot, completed_at, codes, refreshed_codes, isolated=isolated,
            )
        if exclusions and request.record_exclusions is not None:
            request.record_exclusions(exclusions, requested_at)
        return prices

    def _fixed_session_quotes(
        self,
        codes: Sequence[str] | None,
        observed_at: datetime,
        *,
        force: bool = False,
        preview_context: PreviewContext | None = None,
        cancelled: Callable[[], bool] | None = None,
    ) -> tuple[MarketQuote, ...] | None:
        _require_current_round(cancelled)
        observed_at = ShanghaiNow(observed_at)
        context = preview_context or self._preview_context
        if context is not None and force:
            return None
        if context is None and observed_at.hour * 60 + observed_at.minute < self._quote_sessions.morning_open:
            return ()
        anchor = context.market_as_of if context is not None else QuoteSnapshotTime(
            observed_at, sessions=self._quote_sessions,
        )
        if anchor is None:
            return None
        close_snapshot = context is not None or anchor.hour * 60 + anchor.minute >= self._quote_sessions.afternoon_close
        # The canonical quote index remains the sole owner. Fixed-session
        # reuse keeps the supplier's source/receipt/version identity intact.
        with self._state_lock:
            if codes is None and not any(
                (source_time := self._states[source].last_source_time) is not None
                and QuoteFreshnessAgeSeconds(
                    source_time, observed_at, preview_context=context,
                    sessions=self._quote_sessions,
                ) <= 30.0
                for source in ("tencent_market", "sina")
            ):
                return None
            snapshot = self._latest_snapshot
            selected = tuple(self._latest_by_code) if codes is None else tuple(dict.fromkeys(codes))
            quotes = tuple(self._latest_by_code[code] for code in selected if code in self._latest_by_code)
        valid = tuple(
            quote for quote in quotes
            if quote.price is not None and math.isfinite(quote.price) and quote.price > 0.0
            and (not close_snapshot or quote.source_time >= anchor)
            and QuoteFreshnessAgeSeconds(
                quote.source_time, observed_at, preview_context=context, sessions=self._quote_sessions,
            ) <= 30.0
            and "market_data_degraded" not in quote.execution_restrictions
        )
        _require_current_round(cancelled)
        if codes is None:
            if force and close_snapshot and snapshot is not None:
                # The close retry is already bounded by the scheduler. A full row
                # count cannot prove coverage of a particular expired security.
                expired = {
                    key.partition(".")[0] for key, reason in snapshot.missing_reasons.items()
                    if reason == "freshness_expired"
                }
                # Preserving a previous price can replace the failed row's missing
                # marker. Its original timestamp still identifies the unfilled close.
                expired.update(
                    quote.code for quote in quotes if quote.price is not None and quote.source_time < anchor
                )
                if any(IsProvisionalClose(quote, observed_at) and not QuoteStReasons(quote) for quote in valid):
                    return None
                if expired and not expired.issubset(quote.code for quote in valid):
                    return None
            return valid if len(valid) >= self._minimum_market_rows else None
        return valid if valid and len(valid) == len(selected) else None

    def _target_quote_observations(
        self,
        request: _TargetQuoteRequest,
        normalized_codes: tuple[str, ...],
        *,
        physical_source: str,
    ) -> Sequence[SourceObservation]:
        quote_request = {"codes": normalized_codes, "fields": ["realtime_quote"]}
        cancellation = CancellationEvent(request.cancelled)
        observation_request = SourceObservationRequest(
            physical_source,
            request.dataset,
            ",".join(normalized_codes),
            quote_request,
            lambda: self._tencent.fetch_quotes(
                normalized_codes,
                timeout_seconds=_target_quote_timeout_seconds(request.deadline, self._wall_clock),
                cancel_event=cancellation,
            ),
            request.requested_at,
            request.force
            or request.preview_context is not None
            or (not request.isolated and self._preview_context is not None),
            request.deadline,
            1,
            request.isolated,
            cancellation=cancellation,
        )
        if self._source_lanes is None or request.isolated:
            return self._sources.fetch_source_observations(observation_request)
        identity = self._sources.lane_identity(
            SourceLaneIdentityRequest(
                request.dataset,
                "tencent",
                ",".join(normalized_codes),
                quote_request,
                request.requested_at,
                request.force,
                request.deadline,
            )
        )
        submit = self._source_lanes.submit_urgent if request.urgent else self._source_lanes.submit
        lane_future = submit(
            request.lane,
            identity,
            request.requested_at,
            self._sources.fetch_source_observations,
            observation_request,
        )
        if request.deadline is None:
            return lane_future.result()
        remaining = max(0.0, (request.deadline - self._wall_clock()).total_seconds())
        try:
            return lane_future.result(timeout=remaining)
        except FutureTimeoutError:
            cancellation.set()
            if not lane_future.cancel():
                wait((lane_future,))
            raise

    def _commit_candidate_snapshot_locked(
        self,
        observations: Sequence[SourceObservation],
        snapshot: CanonicalMarketSnapshot,
        completed_at: datetime,
        codes: Sequence[str],
        refreshed_codes: frozenset[str],
        *,
        isolated: bool,
    ) -> tuple[MarketQuote, ...]:
        commit_started = self._monotonic()
        previous = self._latest_snapshot
        commit_snapshot = OverlayCanonicalSnapshot(
            previous, snapshot, merge_epoch=self._versions.advance("targeted_commit")
        )
        # Request failure facts remain observable even when no quote wins the
        # overlay. Quote adoption must not erase this attempt's diagnosis.
        commit_snapshot = replace(
            _with_snapshot_degradation(commit_snapshot, set(snapshot.degraded_reasons)),
            missing_reasons={**commit_snapshot.missing_reasons, **snapshot.missing_reasons},
        )
        committed = {quote.code: quote for quote in commit_snapshot.quotes}
        successful_codes = {
            quote.code for quote in snapshot.quotes
            if quote.code in refreshed_codes and committed.get(quote.code) == quote
        }
        self._remember_observations_locked(
            tuple(observation for observation in observations if observation.subject_key in successful_codes), completed_at,
        )
        missing_codes = set(codes) - successful_codes
        if missing_codes:
            commit_snapshot = self._retain_failed_target_quotes_locked(
                _with_snapshot_degradation(commit_snapshot, {"tencent:partial_response"}), missing_codes,
                restrict_execution=not isolated,
            )
        selected_codes = set(codes)
        self._latest_snapshot = commit_snapshot
        self._latest_changes = TargetedMarketChanges(previous, commit_snapshot, codes)
        if previous is None:
            self._latest_by_code = {quote.code: quote for quote in commit_snapshot.quotes}
        else:
            for quote in commit_snapshot.quotes:
                if quote.code in selected_codes:
                    self._latest_by_code[quote.code] = quote
        self._merge_count += 1
        self._conflict_count += len(snapshot.conflicts)
        self.record_local_latency(
            "targeted_overlay_commit",
            ElapsedMilliseconds(commit_started, self._monotonic()),
        )
        return tuple(self._latest_by_code[code] for code in codes if code in self._latest_by_code)

    def _retain_failed_target_quotes_locked(
        self, snapshot: CanonicalMarketSnapshot, failed_codes: set[str],
        *,
        restrict_execution: bool,
    ) -> CanonicalMarketSnapshot:
        retained = {
            code: replace(quote, execution_restrictions=tuple(sorted({
                *quote.execution_restrictions, "market_data_degraded",
            }))) if restrict_execution else quote
            for code in failed_codes if (quote := self._latest_by_code.get(code)) is not None
        }
        previous_sources = self._latest_snapshot.field_sources if self._latest_snapshot is not None else {}
        return replace(
            snapshot,
            quotes=tuple(
                retained.get(quote.code, quote) for quote in snapshot.quotes
                if quote.code not in failed_codes or quote.code in retained
            ),
            field_sources={
                **snapshot.field_sources,
                **{code: previous_sources[code] for code in retained if code in previous_sources},
            },
            missing_reasons={
                **snapshot.missing_reasons,
                **{f"{code}.price.tencent": "targeted_quote_missing" for code in sorted(failed_codes)},
            },
        )

    def _retain_targeted_quotes(
        self, codes: Sequence[str], reason: str, cancelled: Callable[[], bool] | None,
        *,
        isolated: bool,
    ) -> tuple[MarketQuote, ...]:
        with self._state_lock:
            _require_current_round(cancelled)
            return self._retain_targeted_quotes_locked(codes, reason, isolated=isolated)

    def _retain_targeted_quotes_locked(
        self, codes: Sequence[str], reason: str, *, isolated: bool,
    ) -> tuple[MarketQuote, ...]:
        previous = self._latest_snapshot
        if previous is None:
            return ()
        snapshot = self._retain_failed_target_quotes_locked(
            _with_snapshot_degradation(previous, {reason}), set(codes),
            restrict_execution=not isolated,
        )
        self._latest_snapshot = snapshot
        self._latest_changes = TargetedMarketChanges(previous, snapshot, codes)
        for quote in snapshot.quotes:
            if quote.code in codes:
                self._latest_by_code[quote.code] = quote
        return tuple(self._latest_by_code[code] for code in codes if code in self._latest_by_code)

    def update_reference_observations(self, observations: Sequence[SourceObservation]) -> None:
        with self._state_lock:
            self._update_reference_observations_locked(observations)

    def reference_observations(self, codes: Sequence[str]) -> tuple[SourceObservation, ...]:
        selected = set(codes)
        if not selected:
            return ()
        with self._state_lock:
            return tuple(observation for code, observation in self._reference_observations.items() if code in selected)

    def _update_reference_observations_locked(
        self,
        observations: Sequence[SourceObservation],
    ) -> None:
        calendar_changed = False
        for observation in observations:
            if observation.status != "success" or observation.fields.get("is_open") is not True:
                continue
            try:
                open_date = date.fromisoformat(observation.subject_key)
            except ValueError:
                continue
            if open_date not in self._calendar_open_dates:
                self._calendar_open_dates.add(open_date)
                calendar_changed = True
        if calendar_changed:
            self._calendar_open_dates_sorted = tuple(sorted(self._calendar_open_dates))
        for observation in observations:
            if observation.status != "success" or len(observation.subject_key) != 6:
                continue
            self._merge_reference_observation_locked(observation)
        if calendar_changed:
            self._reference_observations = {
                code: self._with_listing_sessions(observation)
                for code, observation in self._reference_observations.items()
            }

    def _merge_reference_observation_locked(self, incoming: SourceObservation) -> None:
        current = self._reference_observations.get(incoming.subject_key)
        if current is None:
            merged = incoming
        else:
            incoming_wins = ShouldReplaceReference(current, incoming)
            winner, supplement = (incoming, current) if incoming_wins else (current, incoming)
            fields = dict(supplement.fields)
            fields.update(winner.fields)
            missing_reasons = dict(supplement.missing_reasons)
            missing_reasons.update(winner.missing_reasons)
            for field, value in fields.items():
                if value is not None:
                    missing_reasons.pop(field, None)
            merged = replace(
                winner,
                fields=fields,
                missing_reasons=missing_reasons,
                payload_hash="",
            )
        self._reference_observations[incoming.subject_key] = self._with_listing_sessions(merged)

    def _with_listing_sessions(self, observation: SourceObservation) -> SourceObservation:
        listing_raw = observation.fields.get("listing_date")
        self._load_listing_open_dates_locked()
        open_dates = self._calendar_open_dates_sorted
        if not isinstance(listing_raw, str):
            return observation
        try:
            listing_date = date.fromisoformat(listing_raw)
        except ValueError:
            return observation
        observed_date = ShanghaiNow(observation.observed_at).date()
        if not open_dates:
            return observation
        sessions = bisect_right(open_dates, observed_date) - bisect_left(open_dates, listing_date)
        if sessions <= 0:
            return observation
        fields = dict(observation.fields)
        fields["listing_age_sessions"] = float(sessions)
        fields["has_price_limit"] = sessions >= 6
        board = str(fields.get("board") or "")
        fields["exchange_limit_pct"] = (20.0 if board in {"chinext", "star"} else 10.0) if sessions >= 6 else None
        return replace(
            observation,
            fields=fields,
            payload_hash="",
        )

    def _load_listing_open_dates_locked(self) -> None:
        if self._calendar_open_dates_sorted or self._listing_open_dates is None:
            return
        now = self._monotonic()
        if now < self._listing_open_dates_retry_at:
            return
        self._listing_open_dates_retry_at = now + 30.0
        try:
            open_dates = tuple(day for day in self._listing_open_dates() if isinstance(day, date))
        except (OSError, RuntimeError, TypeError, ValueError):
            return
        if not open_dates:
            return
        self._calendar_open_dates.update(open_dates)
        self._calendar_open_dates_sorted = tuple(sorted(self._calendar_open_dates))

    def _remember_observations_locked(
        self,
        observations: Sequence[SourceObservation],
        observed_at: datetime,
    ) -> None:
        for observation in observations:
            if RejectionReason(observation, observed_at) is not None:
                continue
            by_source = self._latest_observations.setdefault(observation.subject_key, {})
            source = observation.source.strip().lower()
            current = by_source.get(source)
            if current is None or BuildObservationVersion(observation) >= BuildObservationVersion(current):
                by_source[source] = observation

    def canonical_snapshot(self) -> CanonicalMarketSnapshot | None:
        with self._state_lock:
            return self._latest_snapshot

    def current_quotes(self, codes: Sequence[str]) -> Sequence[MarketQuote]:
        with self._state_lock:
            return tuple(self._latest_by_code[code] for code in codes if code in self._latest_by_code)

    def health(self) -> MarketGatewayHealthStatus:
        now = self._monotonic()
        measured_at = self._wall_clock()
        with self._state_lock:
            reference_rows = tuple(self._reference_observations.values())
            listing_date_rows = sum(
                isinstance(observation.fields.get("listing_date"), str) for observation in reference_rows
            )
            listing_age_rows = sum(
                isinstance(observation.fields.get("listing_age_sessions"), (int, float))
                and not isinstance(observation.fields.get("listing_age_sessions"), bool)
                for observation in reference_rows
            )
            complete_rows = sum(
                isinstance(observation.fields.get("listing_date"), str)
                and isinstance(observation.fields.get("listing_age_sessions"), (int, float))
                and not isinstance(observation.fields.get("listing_age_sessions"), bool)
                for observation in reference_rows
            )
            return MarketGatewayHealthStatus(
                latest_source=self._latest_source,
                cached_rows=len(self._latest_by_code),
                merge_count=self._merge_count,
                conflict_count=self._conflict_count,
                snapshot=self._latest_snapshot,
                changes=self._latest_changes,
                route=self._last_route_outcome,
                source_lanes=self._source_lanes.status() if self._source_lanes is not None else None,
                security_master=SecurityMasterHealthStatus(
                    total_rows=len(reference_rows),
                    listing_date_rows=listing_date_rows,
                    listing_age_rows=listing_age_rows,
                    complete_rows=complete_rows,
                    provider="free_market+production_calendar",
                    tushare_required=False,
                    persistence_schedule_error_count=0,
                ),
                sources={
                    name: MarketSourceHealthStatus(
                        planned_count=state.planned_count,
                        success_count=state.success_count,
                        error_count=state.error_count,
                        timeout_count=state.timeout_count,
                        physical_failure_count=state.physical_failure_count,
                        physical_fetch_inflight_count=state.physical_fetch_inflight_count,
                        circuit_skipped_count=state.circuit_skipped_count,
                        superseded_count=state.superseded_count,
                        recovery_probe_count=state.recovery_probe_count,
                        recovery_probe_success_count=state.recovery_probe_success_count,
                        consecutive_failures=state.failures,
                        circuit_open=state.open_until > now,
                        last_latency_ms=round(state.last_latency_ms, 2),
                        p50_latency_ms=CalculateMarketLatencyPercentile(state.latencies_ms, 0.50),
                        p95_latency_ms=CalculateMarketLatencyPercentile(state.latencies_ms, 0.95),
                        last_error_code=state.last_error_code,
                        data_age_seconds=(
                            max(0.0, (measured_at - state.last_source_time).total_seconds())
                            if state.last_source_time is not None
                            else None
                        ),
                    )
                    for name, state in self._states.items()
                },
                cache=self._cache.status() if self._cache is not None else None,
                latency_waterfall=self._latency.status(),
            )

    def record_planned(self, source: str) -> None:
        with self._state_lock:
            self._states[source].planned_count += 1

    def _is_open(self, source: str) -> bool:
        with self._state_lock:
            return self._states[source].open_until > self._monotonic()

    def fetch_physical(
        self,
        source: str,
        fetcher: Callable[[], Sequence[MarketQuote]],
        minimum_rows: int,
        cancellation: threading.Event | None = None,
    ) -> tuple[Sequence[MarketQuote], float]:
        if self._is_open(source):
            self._record_skipped_open(source)
            raise MarketDataFailedError(source, "circuit_open")
        self._probe_recovering_source(source)
        started = self._monotonic()
        try:
            with self._state_lock:
                self._states[source].physical_fetch_inflight_count += 1
            try:
                quotes = tuple(fetcher())
            finally:
                with self._state_lock:
                    self._states[source].physical_fetch_inflight_count -= 1
        except MarketDataNoDataError as exc:
            _require_current_round(cancellation.is_set if cancellation is not None else None)
            self.record_local_latency("external_source", ElapsedMilliseconds(started, self._monotonic()))
            self._record(source, False, started, exc)
            raise
        except Exception as exc:
            _require_current_round(cancellation.is_set if cancellation is not None else None)
            self.record_local_latency("external_source", ElapsedMilliseconds(started, self._monotonic()))
            self._record(source, False, started, exc)
            raise MarketDataFailedError(source, str(exc)) from exc
        _require_current_round(cancellation.is_set if cancellation is not None else None)
        self.record_local_latency("external_source", ElapsedMilliseconds(started, self._monotonic()))
        if len(quotes) < minimum_rows:
            error = MarketDataNoDataError(f"{source}: only {len(quotes)} market rows")
            self._record(source, False, started, error)
            raise error
        return quotes, started

    def record_fetch_result(self, source: str, success: bool, started: float, error: Literal["", "deadline"]) -> None:
        self._record(source, success, started, error)

    def record_deadline(self, source: str) -> None:
        self._record(source, False, self._monotonic(), "deadline", physical=False)

    def record_superseded(self, source: str) -> None:
        with self._state_lock:
            self._states[source].superseded_count += 1

    def _record(
        self,
        source: str,
        success: bool,
        started: float,
        error: Exception | Literal["", "deadline"],
        *,
        physical: bool = True,
    ) -> None:
        elapsed_ms = (self._monotonic() - started) * 1000.0
        with self._state_lock:
            state = self._states[source]
            state.last_latency_ms = elapsed_ms
            state.latencies_ms.append(elapsed_ms)
            if success:
                state.failures = 0
                state.success_count += 1
                state.last_error_code = None
                state.open_until = 0.0
                return
            state.error_count += 1
            message = str(error).lower()
            if any(marker in message for marker in ("timeout", "timed out", "deadline", "late")):
                state.timeout_count += 1
            state.last_error_code = ClassifyMarketCacheError(error) if isinstance(error, Exception) else error or None
            if not physical:
                return
            state.failures += 1
            state.physical_failure_count += 1
            if state.failures >= self._failure_limit:
                state.open_until = self._monotonic() + self._breaker_seconds

    def record_source_time(self, source: str, source_time: datetime) -> None:
        with self._state_lock:
            state = self._states[source]
            if state.last_source_time is None or source_time > state.last_source_time:
                state.last_source_time = source_time

    def record_local_latency(self, stage: str, duration_ms: float) -> None:
        self._latency.record_duration(stage, duration_ms)

    def _probe_recovering_source(self, source: str) -> None:
        probe = self._recovery_probes.get(source)
        if probe is None:
            return
        now = self._monotonic()
        with self._state_lock:
            state = self._states[source]
            recovering = state.failures >= self._failure_limit and 0.0 < state.open_until <= now
            if not recovering:
                return
            state.recovery_probe_count += 1
        started = self._monotonic()
        try:
            probe()
        except Exception as exc:
            self._record(source, False, started, exc)
            raise MarketDataFailedError(source, "recovery_probe_failed") from exc
        with self._state_lock:
            state = self._states[source]
            state.recovery_probe_success_count += 1
            state.failures = 0
            state.open_until = 0.0
            state.last_error_code = None

    def _record_skipped_open(self, source: str) -> None:
        with self._state_lock:
            state = self._states[source]
            state.circuit_skipped_count += 1
            state.last_error_code = "circuit_open"


def _target_quote_timeout_seconds(
    deadline: datetime | None,
    wall_clock: Callable[[], datetime],
) -> float | None:
    if deadline is None:
        return None
    remaining = max(
        _TARGET_QUOTE_MIN_TRANSPORT_TIMEOUT_SECONDS,
        (deadline - wall_clock()).total_seconds(),
    )
    commit_reserve = min(_TARGET_QUOTE_MAX_COMMIT_RESERVE_SECONDS, remaining / 3.0)
    return max(_TARGET_QUOTE_MIN_TRANSPORT_TIMEOUT_SECONDS, remaining - commit_reserve)


def _try_columnar_snapshot(
    snapshot: CanonicalMarketSnapshot,
    *,
    config_version: str,

) -> tuple[CanonicalMarketSnapshot, ColumnarQuoteBatch | None]:
    try:
        columnar = ColumnarQuoteBatch.from_snapshot(
            snapshot,
            config_version=config_version,

        )
    except (PolarsError, RuntimeError, TypeError, ValueError):
        degraded = _with_snapshot_degradation(snapshot, {"columnar_projection_failed"})
        return degraded, None
    return snapshot, columnar


def _columnar_failure_changes(
    previous: CanonicalMarketSnapshot | None,
    current: CanonicalMarketSnapshot,
) -> NormalizedMarketChangeSet:
    previous_quotes = {} if previous is None else {quote.code: quote for quote in previous.quotes}
    current_quotes = {quote.code: quote for quote in current.quotes}
    previous_codes = set(previous_quotes)
    current_codes = set(current_quotes)
    dirty_codes = tuple(sorted(previous_codes | current_codes))
    dimensions = (*previous_quotes.values(), *current_quotes.values())
    return NormalizedMarketChangeSet(
        merge_epoch=current.merge_epoch,
        inserted_codes=tuple(sorted(current_codes - previous_codes)),
        updated_codes=tuple(sorted(current_codes & previous_codes)),
        removed_codes=tuple(sorted(previous_codes - current_codes)),
        previous_merge_epoch=None if previous is None else previous.merge_epoch,
        dirty_boards=tuple(sorted({quote.board.value for quote in dimensions})),
        dirty_industries=tuple(sorted({quote.industry for quote in dimensions if quote.industry})),
        dirty_field_families=("board", "industry", "quote_identity", "quote_liquidity", "quote_price", "risk"),
        risk_changed_codes=dirty_codes,
        overlay_only=False,
        full_invalidation_reason="columnar_projection_failed",
    )


def _with_snapshot_degradation(
    snapshot: CanonicalMarketSnapshot,
    reasons: set[str],
) -> CanonicalMarketSnapshot:
    merged_reasons = tuple(sorted({*snapshot.degraded_reasons, *reasons}))
    categories = set(snapshot.failure_categories)
    if any("last_valid_snapshot" in reason or "late" in reason for reason in merged_reasons):
        categories.add("stale")
    if any(
        marker in reason for reason in merged_reasons for marker in ("failed", "unavailable", "circuit_open", "no_data")
    ):
        categories.add("failed")
    if merged_reasons and not categories:
        categories.add("degraded")
    status = snapshot.status
    if "stale" in categories:
        status = "stale"
    elif status == "fresh" and merged_reasons:
        status = "degraded"
    return replace(
        snapshot,
        degraded_reasons=merged_reasons,
        failure_categories=tuple(sorted(categories)),
        status=status,
    )


def _has_positive_target_price(observation: SourceObservation) -> bool:
    price = observation.fields.get("price")
    return (
        isinstance(price, (int, float)) and not isinstance(price, bool)
        and math.isfinite(price) and price > 0.0
    )


def _require_current_round(cancelled: Callable[[], bool] | None) -> None:
    if cancelled is not None and cancelled():
        raise MarketDataDeadlineExceededError("round_input_cancelled")


__all__ = ["MarketDataGateway"]
