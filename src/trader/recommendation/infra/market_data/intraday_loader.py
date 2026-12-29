"""Intraday minute cache and bounded loading operations."""

from __future__ import annotations

import threading
from collections.abc import Callable, Mapping, Sequence
from concurrent.futures import FIRST_COMPLETED, Future, wait
from concurrent.futures import TimeoutError as FutureTimeoutError
from dataclasses import dataclass, field, replace
from datetime import datetime
from typing import TYPE_CHECKING, TypedDict, cast
from zoneinfo import ZoneInfo

if TYPE_CHECKING:
    from typing_extensions import Unpack

from trader.infra.cache_contracts import CacheIdentity
from trader.infra.cancellation import CancellationEvent
from trader.infra.serialization.canonical import ContentHash
from trader.infra.workers import (
    SubmitOrReject,
    WorkerExecutor,
)
from trader.recommendation.application.runtime.source_lanes import SourceRequestSupersededError
from trader.recommendation.domain.market.models import Board, FeatureSnapshot
from trader.recommendation.domain.market.refresh import IntradayInputIdentity, IntradayRefreshResult
from trader.recommendation.domain.market.tail import (
    TAIL_SIGNAL_VALUE_FIELDS,
    DeriveTailSignals,
    MinuteBar,
    TailSignalPolicy,
)
from trader.recommendation.domain.publication.preview import PreviewContext
from trader.recommendation.infra.market_data.market_cache_identity import (
    AddActionRestriction,
    BuildMinuteVersion,
    BuildSourceBatchIdentity,
    MinuteContentVersion,
)
from trader.recommendation.infra.market_data.market_feature_cache_entries import IntradayCacheEntry
from trader.recommendation.infra.market_data.market_task_runner import MarketTaskRunner
from trader.recommendation.infra.market_data.provider_ports import IntradaySourcePort

_SHANGHAI = ZoneInfo("Asia/Shanghai")


@dataclass(frozen=True, slots=True)
class IntradayBoardCounts:
    """Dispatch and retained signal coverage are separate partitions of the same codes."""

    board: Board
    planned: int
    sent: int
    reused: int
    undispatched: int
    no_data: int
    incomplete: int
    covered: int
    stale: int
    failed: int


@dataclass(frozen=True, slots=True)
class IntradayRound:
    """Latest completed shared refresh, independent of later per-profile scoring reads."""

    checked_at: datetime
    completed_at: datetime
    latest_source_time: datetime | None
    last_error_code: str | None
    boards: tuple[IntradayBoardCounts, ...]


@dataclass(frozen=True)
class IntradayLoaderStatus:
    entries: int
    success_count: int
    error_count: int
    last_error: str
    out_of_order_count: int
    requested_rows: int
    covered_rows: int
    latest_source_time: str
    sources: tuple[str, ...]
    data_versions: tuple[str, ...]
    latest_round: IntradayRound | None


@dataclass(slots=True)
class _IntradayDispatch:
    owns_batch: bool = False
    sent: set[str] = field(default_factory=set)
    reused: set[str] = field(default_factory=set)
    failed: set[str] = field(default_factory=set)
    last_error_code: str | None = None


@dataclass(frozen=True)
class _IntradayLoadRequest:
    codes: tuple[str, ...]
    observed_at: datetime
    action_restrictions: dict[str, set[str]] | None
    deadline: float
    preview_context: PreviewContext | None = None
    cancelled: Callable[[], bool] | None = None
    dispatch: _IntradayDispatch = field(default_factory=_IntradayDispatch)


@dataclass
class _IntradayLoadState:
    request: _IntradayLoadRequest
    result: dict[str, tuple[MinuteBar, ...]]
    previous: dict[str, IntradayCacheEntry]


class IntradayLoaderOptions(TypedDict):
    tail_policy: TailSignalPolicy
    workers: int
    minute_pool: WorkerExecutor
    ttl_seconds: float
    batch_timeout_seconds: float
    capacity: int
    monotonic: Callable[[], float]


class IntradayLoader:
    def __init__(
        self,
        client: IntradaySourcePort | None,
        runner: MarketTaskRunner,
        **options: Unpack[IntradayLoaderOptions],
    ) -> None:
        self._client = client
        self._runner = runner
        self._tail_policy = options["tail_policy"]
        workers = options["workers"]
        if type(workers) is not int or workers < 1:
            raise ValueError("intraday workers must be a positive integer")
        self._workers = workers
        self._minute_pool = options["minute_pool"]
        self._ttl_seconds = max(1.0, options["ttl_seconds"])
        self._batch_timeout_seconds = max(0.01, options["batch_timeout_seconds"])
        self._capacity = max(1, options["capacity"])
        self._monotonic = options["monotonic"]
        self._lock = threading.Lock()
        self._entries: dict[str, IntradayCacheEntry] = {}
        self._success_count = 0
        self._error_count = 0
        self._last_error = ""
        self._out_of_order_count = 0
        self._requested_rows = 0
        self._covered_rows = 0
        self._latest_source_time = ""
        self._sources: tuple[str, ...] = ()
        self._data_versions: tuple[str, ...] = ()
        self._latest_round: IntradayRound | None = None
        self._preview_context: PreviewContext | None = None

    def prepare_preview(self, context: PreviewContext | None) -> None:
        with self._lock:
            if self._preview_context != context:
                self._entries.clear()
                self._latest_round = None
                self._preview_context = context

    def refresh(
        self, codes: Sequence[str], observed_at: datetime, *, boards: Mapping[str, Board], deadline: datetime | None = None,
        cancelled: Callable[[], bool] | None = None,
    ) -> IntradayRefreshResult:
        observed_at = observed_at.astimezone(_SHANGHAI)
        requested = tuple(sorted(set(codes)))
        request = self._request(requested, observed_at, None, deadline, cancelled)
        self._load(request)
        completed_at = max(observed_at, self._runner.wall_clock()).astimezone(_SHANGHAI)
        restrictions: dict[str, set[str]] = {}
        # Use the same retained view as the scoring reader, including expiry/fallback qualification.
        retained = self.cached(requested, action_restrictions=restrictions, observed_at=completed_at)
        inputs = tuple(
            IntradayInputIdentity(
                code,
                MinuteContentVersion(retained.get(code, ())),
                tuple(sorted(restrictions.get(code, set()))) if retained.get(code) else ("intraday_no_data",),
                max((bar.source_time for bar in retained.get(code, ())), default=None),
                max((bar.received_time for bar in retained.get(code, ())), default=None),
            )
            for code in requested
        )
        version = ContentHash([(item.code, item.content_version, item.restrictions) for item in inputs])
        self._record_round(request, boards, retained, restrictions, completed_at)
        return IntradayRefreshResult(inputs, f"intraday:{version}", observed_at, completed_at)

    def load(
        self,
        codes: Sequence[str],
        observed_at: datetime,
        *,
        action_restrictions: dict[str, set[str]] | None = None,
        deadline: datetime | None = None,
        cancelled: Callable[[], bool] | None = None,
    ) -> Mapping[str, tuple[MinuteBar, ...]]:
        return self._load(self._request(codes, observed_at, action_restrictions, deadline, cancelled))

    def _request(
        self,
        codes: Sequence[str],
        observed_at: datetime,
        action_restrictions: dict[str, set[str]] | None,
        deadline: datetime | None,
        cancelled: Callable[[], bool] | None,
    ) -> _IntradayLoadRequest:
        return _IntradayLoadRequest(
            tuple(codes),
            observed_at,
            action_restrictions,
            self._monotonic() + min(self._batch_timeout_seconds, max(0.0, (deadline - self._runner.wall_clock()).total_seconds())) if deadline is not None else self._monotonic() + self._batch_timeout_seconds,
            self._preview_context,
            cancelled,
        )

    def _load(self, request: _IntradayLoadRequest) -> Mapping[str, tuple[MinuteBar, ...]]:
        source_lanes = self._runner.source_lanes
        if source_lanes is not None and not source_lanes.owns_current_thread("eastmoney_intraday"):
            return self._load_via_source_lane(request)
        return self._load_local(request)

    def _load_via_source_lane(
        self,
        request: _IntradayLoadRequest,
    ) -> Mapping[str, tuple[MinuteBar, ...]]:
        source_lanes = self._runner.source_lanes
        assert source_lanes is not None
        identity = BuildSourceBatchIdentity("intraday_minutes", request.codes, request.observed_at)
        if request.preview_context is not None:
            identity = BuildSourceBatchIdentity(
                "intraday_minutes",
                request.codes,
                request.observed_at,
                preview_run_id=request.preview_context.run_id,
                market_trade_date=request.preview_context.market_trade_date,
            )
        lane_restrictions: dict[str, set[str]] = {}
        lane_future = source_lanes.submit(
            "eastmoney_intraday",
            identity,
            request.observed_at,
            self._load_local,
            replace(request, action_restrictions=lane_restrictions),
        )
        try:
            lane_result = lane_future.result(timeout=max(0.0, request.deadline - self._monotonic()))
        except FutureTimeoutError:
            # Another profile may have joined or refreshed this queued request.
            # Its own batch deadline stops expired I/O when the lane reaches it.
            if lane_future.running():
                wait((lane_future,))
            return self._retain_after_batch_failure(request)
        except SourceRequestSupersededError:
            return self._retain_after_batch_failure(request, reason="intraday_request_superseded")
        if self._monotonic() >= request.deadline:
            return self._retain_after_batch_failure(request)
        for code, restrictions in lane_restrictions.items():
            for restriction in restrictions:
                AddActionRestriction(request.action_restrictions, code, restriction)
        return lane_result

    def _retain_after_batch_failure(
        self,
        request: _IntradayLoadRequest,
        *,
        reason: str = "intraday_batch_deadline",
    ) -> Mapping[str, tuple[MinuteBar, ...]]:
        if request.cancelled is not None and request.cancelled():
            raise RuntimeError("round_input_cancelled")
        with self._lock:
            now = self._monotonic()
            fallback = {
                code: entry.bars
                for code in request.codes
                if (entry := self._entries.get(code)) is not None and entry.expires_at > now
            }
            self._requested_rows = len(request.codes)
            self._covered_rows = sum(bool(fallback.get(code)) for code in request.codes)
            self._error_count += 1
            self._last_error = reason
            request.dispatch.last_error_code = reason
        cache = self._runner.cache
        if request.preview_context is not None:
            for code in fallback:
                self._cache_intraday_timeout(request, code, self._entries.get(code))
        if cache is not None and request.preview_context is None:
            for code, bars in fallback.items():
                if not bars:
                    continue
                identity = self._intraday_cache_identity(code, request.observed_at)
                if not cache.is_actionable(identity, max(bar.source_time for bar in bars)):
                    AddActionRestriction(request.action_restrictions, code, "intraday_data_degraded")
        return fallback

    def _load_local(
        self,
        request: _IntradayLoadRequest,
    ) -> Mapping[str, tuple[MinuteBar, ...]]:
        if self._monotonic() >= request.deadline:
            return self._retain_after_batch_failure(request)
        now = self._monotonic()
        result = self._shared_cached_intraday(request)
        state = _IntradayLoadState(request, result, {})
        with self._lock:
            self._requested_rows = len(request.codes)
            request.dispatch.owns_batch = True
            for code in request.codes:
                entry = self._entries.get(code)
                if entry is not None:
                    state.previous[code] = entry
                if code not in result and entry is not None and entry.expires_at > now:
                    result[code] = entry.bars
                    if entry.degraded:
                        AddActionRestriction(request.action_restrictions, code, "intraday_data_degraded")
                    self._mark_intraday_actionability(request, code, entry.bars)
            request.dispatch.reused.update(code for code, bars in result.items() if bars)
        missing = [code for code in request.codes if code not in result]
        if self._client is None:
            with self._lock:
                self._covered_rows = sum(bool(result.get(code)) for code in request.codes)
                self._last_error = "intraday_client_unavailable"
                request.dispatch.last_error_code = "intraday_client_unavailable"
            return result
        if missing:
            self._fetch_missing_intraday(state, missing)
        self._finalize_intraday_status(state)
        return result

    def _shared_cached_intraday(
        self,
        request: _IntradayLoadRequest,
    ) -> dict[str, tuple[MinuteBar, ...]]:
        result: dict[str, tuple[MinuteBar, ...]] = {}
        cache = self._runner.cache
        if cache is None or request.preview_context is not None:
            return result
        for code in request.codes:
            lookup = cache.get(self._intraday_cache_identity(code, request.observed_at))
            if lookup is not None and lookup.value is not None and (lookup.state == "fresh" or lookup.retry_suppressed):
                result[code] = cast(tuple[MinuteBar, ...], lookup.value)
                if lookup.state == "degraded":
                    AddActionRestriction(request.action_restrictions, code, "intraday_data_degraded")
        return result

    def _fetch_missing_intraday(
        self,
        state: _IntradayLoadState,
        missing: Sequence[str],
    ) -> None:
        source_lanes = self._runner.source_lanes
        batch_deadline = state.request.deadline
        cancelled = CancellationEvent(state.request.cancelled)
        futures: dict[Future[tuple[MinuteBar, ...]], str] = {}
        remaining = iter(dict.fromkeys(missing))
        exhausted = False
        assert self._client is not None
        try:
            while not exhausted or futures:
                if cancelled.is_set() or self._monotonic() >= batch_deadline or (
                    source_lanes is not None and source_lanes.is_stopped("eastmoney_intraday")
                ):
                    break
                while not exhausted and len(futures) < self._workers and self._monotonic() < batch_deadline:
                    code = next(remaining, None)
                    if code is None:
                        exhausted = True
                        break
                    future = SubmitOrReject(
                        self._minute_pool,
                        self._fetch_minutes,
                        code,
                        state.request,
                        cancelled.is_set,
                    )
                    futures[future] = code
                completed, _ = wait(
                    futures,
                    timeout=min(0.05, max(0.0, batch_deadline - self._monotonic())),
                    return_when=FIRST_COMPLETED,
                )
                if cancelled.is_set() or self._monotonic() >= batch_deadline:
                    break
                for future in completed:
                    self._consume_intraday_future(state, futures.pop(future), future)
        finally:
            cancelled.set()
            timed_out = tuple(code for future, code in futures.items() if not future.cancel())
            wait(tuple(future for future in futures if not future.cancelled()))
        if state.request.cancelled is not None and state.request.cancelled():
            raise RuntimeError("round_input_cancelled")
        self._consume_intraday_timeouts(state, timed_out)
        if not timed_out and (futures or not exhausted):
            with self._lock:
                self._last_error = "intraday_batch_deferred"
                state.request.dispatch.last_error_code = "intraday_batch_deferred"

    def _consume_intraday_future(
        self,
        state: _IntradayLoadState,
        code: str,
        future: Future[tuple[MinuteBar, ...]],
    ) -> None:
        old_entry = state.previous.get(code)
        bars, ttl, used_fallback = self._resolve_intraday_result(future, old_entry, state.request.dispatch, code)
        bars = self._preview_minutes(bars, state.request.preview_context)
        state.result[code] = bars
        self._cache_intraday_result(state.request, code, bars, used_fallback)
        if bars or old_entry is None:
            with self._lock:
                expires_in = min(15.0, ttl) if used_fallback else ttl
                self._entries[code] = IntradayCacheEntry(
                    bars,
                    self._monotonic() + expires_in,
                    degraded=state.request.preview_context is not None and used_fallback,
                )

    def _fetch_minutes(
        self, code: str, request: _IntradayLoadRequest, cancelled: Callable[[], bool]
    ) -> tuple[MinuteBar, ...]:
        assert self._client is not None
        # A rejected submission or a cancelled queue entry never reaches the provider.
        with self._lock:
            request.dispatch.sent.add(code)
        if request.preview_context is not None:
            return self._client.fetch_intraday_minutes(
                code,
                now=request.observed_at,
                deadline=request.deadline,
                cancelled=cancelled,
                preview_context=request.preview_context,
            )
        return self._client.fetch_intraday_minutes(
            code, now=request.observed_at, deadline=request.deadline, cancelled=cancelled
        )

    def _preview_minutes(self, bars: tuple[MinuteBar, ...], context: PreviewContext | None) -> tuple[MinuteBar, ...]:
        if context is None:
            return bars
        observed_at = self._runner.wall_clock()
        return tuple(
            bar
            for bar in bars
            if bar.source_time.astimezone(_SHANGHAI).date() == context.market_trade_date
            and bar.source_time <= context.market_as_of
            and bar.source_time <= bar.received_time <= observed_at
        )

    def _resolve_intraday_result(
        self,
        future: Future[tuple[MinuteBar, ...]],
        old_entry: IntradayCacheEntry | None,
        dispatch: _IntradayDispatch,
        code: str,
    ) -> tuple[tuple[MinuteBar, ...], float, bool]:
        ttl = self._ttl_seconds
        used_fallback = False
        try:
            bars = tuple(future.result())
        except (OSError, RuntimeError, ValueError) as exc:
            bars = old_entry.bars if old_entry is not None else ()
            used_fallback = old_entry is not None and bool(old_entry.bars)
            ttl = min(15.0, ttl)
            with self._lock:
                self._error_count += 1
                self._last_error = str(exc)[:240]
                if code in dispatch.sent:
                    dispatch.failed.add(code)
                    dispatch.last_error_code = "intraday_source_failed"
                else:
                    dispatch.last_error_code = "intraday_batch_deferred"
        else:
            if not bars:
                with self._lock:
                    dispatch.failed.add(code)
                    dispatch.last_error_code = "intraday_empty"
            bars, used_fallback = self._record_intraday_success(bars, old_entry)
        if bars and old_entry is not None and BuildMinuteVersion(bars) < BuildMinuteVersion(old_entry.bars):
            bars = old_entry.bars
            used_fallback = True
            ttl = min(15.0, ttl)
            with self._lock:
                self._out_of_order_count += 1
                self._last_error = "out_of_order_intraday_result"
                dispatch.failed.add(code)
                dispatch.last_error_code = "intraday_out_of_order"
        return bars, ttl, used_fallback

    def _record_intraday_success(
        self,
        bars: tuple[MinuteBar, ...],
        old_entry: IntradayCacheEntry | None,
    ) -> tuple[tuple[MinuteBar, ...], bool]:
        with self._lock:
            if bars:
                self._success_count += 1
                return bars, False
            self._error_count += 1
            self._last_error = "empty_intraday_series"
        if old_entry is not None and old_entry.bars:
            return old_entry.bars, True
        return bars, False

    def _cache_intraday_result(
        self,
        request: _IntradayLoadRequest,
        code: str,
        bars: tuple[MinuteBar, ...],
        used_fallback: bool,
    ) -> None:
        cache = self._runner.cache
        if request.preview_context is not None:
            if used_fallback:
                AddActionRestriction(request.action_restrictions, code, "intraday_data_degraded")
            return
        if cache is None:
            return
        identity = self._intraday_cache_identity(code, request.observed_at)
        if not bars:
            cache.put_negative(identity, error_code="intraday_no_data")
            return
        source_time = max(bar.source_time for bar in bars)
        cache.put(
            identity,
            bars,
            data_version=MinuteContentVersion(bars),
            source_time=source_time,
            received_at=max(bar.received_time for bar in bars),
        )
        if used_fallback:
            cache.put_negative(identity, error_code="intraday_refresh_failed")
        if not cache.is_actionable(identity, source_time):
            AddActionRestriction(request.action_restrictions, code, "intraday_data_degraded")

    def _consume_intraday_timeouts(
        self,
        state: _IntradayLoadState,
        codes: Sequence[str],
    ) -> None:
        for code in codes:
            old_entry = state.previous.get(code)
            state.result[code] = old_entry.bars if old_entry is not None else ()
            self._cache_intraday_timeout(state.request, code, old_entry)
            with self._lock:
                self._error_count += 1
                self._last_error = "intraday_batch_deadline"
                if code in state.request.dispatch.sent:
                    state.request.dispatch.failed.add(code)
                state.request.dispatch.last_error_code = "intraday_batch_deadline"
                if code not in state.previous:
                    self._entries[code] = IntradayCacheEntry(
                        (),
                        self._monotonic() + min(15.0, self._ttl_seconds),
                    )

    def _cache_intraday_timeout(
        self,
        request: _IntradayLoadRequest,
        code: str,
        old_entry: IntradayCacheEntry | None,
    ) -> None:
        cache = self._runner.cache
        if request.preview_context is not None:
            if old_entry is not None and old_entry.bars:
                AddActionRestriction(request.action_restrictions, code, "intraday_data_degraded")
                with self._lock:
                    if self._entries.get(code) is old_entry:
                        self._entries[code] = replace(old_entry, degraded=True)
            return
        if cache is None:
            return
        identity = self._intraday_cache_identity(code, request.observed_at)
        if old_entry is not None and old_entry.bars:
            source_time = max(bar.source_time for bar in old_entry.bars)
            cache.put(
                identity,
                old_entry.bars,
                data_version=MinuteContentVersion(old_entry.bars),
                source_time=source_time,
                received_at=max(bar.received_time for bar in old_entry.bars),
            )
        cache.put_negative(identity, error_code="intraday_batch_deadline")
        if old_entry is not None and old_entry.bars:
            self._mark_intraday_actionability(request, code, old_entry.bars)

    def _mark_intraday_actionability(
        self,
        request: _IntradayLoadRequest,
        code: str,
        bars: Sequence[MinuteBar],
    ) -> None:
        cache = self._runner.cache
        if cache is None or not bars or request.preview_context is not None:
            return
        identity = self._intraday_cache_identity(code, request.observed_at)
        if not cache.is_actionable(identity, max(bar.source_time for bar in bars)):
            AddActionRestriction(request.action_restrictions, code, "intraday_data_degraded")

    def _finalize_intraday_status(self, state: _IntradayLoadState) -> None:
        with self._lock:
            self._covered_rows = sum(bool(state.result.get(code)) for code in state.request.codes)
            bars = tuple(bar for code in state.request.codes for bar in state.result.get(code, ()))
            self._latest_source_time = max(
                (bar.source_time.isoformat() for bar in bars),
                default="",
            )
            self._sources = tuple(sorted({bar.source for bar in bars if bar.source}))
            self._data_versions = tuple(sorted({bar.data_version for bar in bars if bar.data_version}))
            excess = len(self._entries) - self._capacity
            if excess > 0:
                requested = set(state.request.codes)
                oldest = sorted(
                    self._entries,
                    key=lambda code: (code in requested, self._entries[code].expires_at, code),
                )[:excess]
                for code in oldest:
                    self._entries.pop(code, None)
            if self._covered_rows == self._requested_rows and not any(
                self._entries[code].degraded for code in state.request.codes if code in self._entries
            ):
                self._last_error = ""

    def _intraday_cache_identity(self, code: str, observed_at: datetime) -> CacheIdentity:
        return self._runner.cache_identity(
            "intraday_minutes",
            "eastmoney",
            code,
            {"code": code, "scale_minutes": 1, "adjust": "none"},
            observed_at,
        )

    def _record_round(
        self,
        request: _IntradayLoadRequest,
        boards: Mapping[str, Board],
        retained: Mapping[str, tuple[MinuteBar, ...]],
        restrictions: Mapping[str, set[str]],
        completed_at: datetime,
    ) -> None:
        groups: dict[Board, set[str]] = {board: set() for board in Board}
        no_data: set[str] = set()
        incomplete: set[str] = set()
        stale: set[str] = set()
        latest: datetime | None = None
        # Coalesced waiters receive the leader's result without dispatching their own batch.
        with self._lock:
            if not request.dispatch.owns_batch and request.dispatch.last_error_code is None:
                return
        for code in request.codes:
            if request.cancelled is not None and request.cancelled():
                return
            groups[boards.get(code, Board.UNSUPPORTED)].add(code)
            bars = retained.get(code)
            if not bars:
                no_data.add(code)
                continue
            signals = DeriveTailSignals(
                bars, observed_at=completed_at, policy=self._tail_policy, preview_context=request.preview_context,
            )
            if signals.return_score is None or signals.volume_score is None:
                incomplete.add(code)
            if signals.latest_at is not None and (latest is None or signals.latest_at > latest):
                latest = signals.latest_at.astimezone(_SHANGHAI)
            if request.preview_context is None and "intraday_data_degraded" in restrictions.get(code, set()):
                stale.add(code)

        with self._lock:
            if self._preview_context != request.preview_context or (
                self._latest_round is not None and (self._latest_round.checked_at, self._latest_round.completed_at)
                > (request.observed_at, completed_at)
            ):
                return
            dispatch = request.dispatch
            error = dispatch.last_error_code
            if error is None:
                if no_data:
                    error = "intraday_empty"
                elif incomplete:
                    error = "intraday_series_incomplete"
                elif stale:
                    error = "intraday_stale"
            counts = tuple(
                IntradayBoardCounts(
                    board=board,
                    planned=len(codes),
                    sent=len(codes & dispatch.sent),
                    reused=len(codes & dispatch.reused),
                    undispatched=len(codes - dispatch.sent - dispatch.reused),
                    no_data=len(codes & no_data),
                    incomplete=len(codes & incomplete),
                    covered=len(codes - no_data - incomplete),
                    stale=len(codes & stale),
                    failed=len(codes & dispatch.failed),
                )
                for board, codes in groups.items()
            )
            self._latest_round = IntradayRound(request.observed_at, completed_at, latest, error, counts)

    def record_feature_coverage(
        self,
        codes: Sequence[str],
        features: Sequence[FeatureSnapshot],
    ) -> None:
        covered_codes = {
            feature.quote.code
            for feature in features
            if all(feature.optional_value(field) is not None for field in TAIL_SIGNAL_VALUE_FIELDS)
        }
        covered_rows = sum(code in covered_codes for code in codes)
        with self._lock:
            self._requested_rows = len(codes)
            self._covered_rows = covered_rows
            if covered_rows == len(codes):
                self._last_error = ""
            elif not self._last_error:
                self._last_error = "intraday_series_incomplete"

    def cached(
        self,
        codes: Sequence[str],
        *,
        action_restrictions: dict[str, set[str]] | None = None,
        observed_at: datetime | None = None,
    ) -> Mapping[str, tuple[MinuteBar, ...]]:
        now = self._monotonic()
        result: dict[str, tuple[MinuteBar, ...]] = {}
        cache = self._runner.cache
        observed_at = observed_at or self._runner.wall_clock()
        if cache is not None and self._preview_context is None:
            for code in codes:
                identity = self._runner.cache_identity(
                    "intraday_minutes",
                    "eastmoney",
                    code,
                    {"code": code, "scale_minutes": 1, "adjust": "none"},
                    observed_at,
                )
                lookup = cache.get(identity)
                if lookup is not None and lookup.value is not None:
                    result[code] = cast(tuple[MinuteBar, ...], lookup.value)
                    if lookup.state == "degraded":
                        AddActionRestriction(action_restrictions, code, "intraday_data_degraded")
        with self._lock:
            for code in codes:
                if code in result:
                    continue
                entry = self._entries.get(code)
                if entry is None or entry.expires_at <= now:
                    continue
                result[code] = self._preview_minutes(entry.bars, self._preview_context)
                self._mark_retained_intraday_actionability(code, entry, observed_at, action_restrictions)
        return result

    def _mark_retained_intraday_actionability(
        self,
        code: str,
        entry: IntradayCacheEntry,
        observed_at: datetime,
        action_restrictions: dict[str, set[str]] | None,
    ) -> None:
        if entry.degraded:
            AddActionRestriction(action_restrictions, code, "intraday_data_degraded")
        cache = self._runner.cache
        if cache is None or not entry.bars or self._preview_context is not None:
            return
        identity = self._intraday_cache_identity(code, observed_at)
        if not cache.is_actionable(identity, max(bar.source_time for bar in entry.bars)):
            AddActionRestriction(action_restrictions, code, "intraday_data_degraded")

    def status(self) -> IntradayLoaderStatus:
        with self._lock:
            return IntradayLoaderStatus(
                entries=len(self._entries),
                success_count=self._success_count,
                error_count=self._error_count,
                last_error=self._last_error,
                out_of_order_count=self._out_of_order_count,
                requested_rows=self._requested_rows,
                covered_rows=self._covered_rows,
                latest_source_time=self._latest_source_time,
                sources=self._sources,
                data_versions=self._data_versions,
                latest_round=self._latest_round,
            )

    def entries(self) -> Mapping[str, IntradayCacheEntry]:
        with self._lock:
            return dict(self._entries)


__all__ = ["IntradayBoardCounts", "IntradayLoader", "IntradayLoaderStatus", "IntradayRound"]
