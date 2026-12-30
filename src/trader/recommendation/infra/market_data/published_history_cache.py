"""Recommendation projection of the download-owned active history snapshot."""

from __future__ import annotations

import threading
from bisect import bisect_right
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import date, datetime, time
from decimal import Decimal
from functools import partial

from trader.download.application.read_published_history import ReadPublishedHistoryUseCase
from trader.download.domain.published_history import (
    PublishedHistoryCell,
    PublishedHistoryManifest,
    PublishedHistoryWindow,
)
from trader.infra.cache_contracts import CanonicalJsonBytes
from trader.recommendation.application.history_quotes import FrozenPriceSource, FrozenSeatPrices
from trader.recommendation.application.ports.market_data import MarketDataPendingError, MarketDataUnavailableError
from trader.recommendation.application.runtime.schedule import SHANGHAI
from trader.recommendation.domain.market.epochs import DailyFeaturePack, DailyFeatureRow, DataPlaneCoverageEvidence
from trader.recommendation.domain.market.history_alignment import ModelHistoryQuality
from trader.recommendation.domain.market.history_metrics import (
    BuildHistoryContext,
    DailyBar,
    HistoryContext,
    RequireQfqHistory,
)
from trader.recommendation.domain.market.price_basis import HistoryPriceAnchor, HistoryPriceBasis
from trader.recommendation.domain.market.quality import FieldQualityState, FieldValue
from trader.recommendation.domain.market.v1.features import (
    LEARNED_RANK_FEATURE_IDS,
    CalculateLearnedRankFeatures,
    LearnedRankDailyPoint,
)
from trader.recommendation.domain.market.v5.features import (
    SEQUENCE_STEPS,
    CalculatePriceVolumeSequence,
    ModelPriceVolumeSequence,
    PriceVolumePoint,
)
from trader.recommendation.domain.outcomes.models import (
    D25CloseEvidence,
    OutcomeBar,
    OutcomeTarget,
    TomorrowCloseEvidence,
)
from trader.recommendation.domain.publication.preview import PreviewContext
from trader.recommendation.infra.market_data.aligned_history_bars import AlignedHistoryBars
from trader.recommendation.infra.market_data.published_history_bars import OutcomeBars
from trader.recommendation.infra.market_data.shared_history_projection import SharedHistoryProjection

_RAW_RETENTION_SESSIONS = 20


@dataclass(frozen=True, slots=True)
class PublishedHistoryStatus:
    state: str
    snapshot_hash: str | None
    data_cutoff: date | None
    entries: int
    raw_rows: int
    profile_entries: int
    universe_rows: int
    covered_rows: int
    error_count: int
    data_versions: tuple[str, ...]
    out_of_order_count: int
    maintenance_state: str
    maintenance_reason: str | None
    maintenance_stage: str | None
    maintenance_completed_units: int
    maintenance_total_units: int
    disk_snapshot_hash: str | None = None
    outcome_snapshot_hash: str | None = None
    outcome_disk_snapshot_hash: str | None = None
    restart_required: bool = False
    estimated_history_codes: int = 0
    suspended_history_codes: int = 0
    history_scan_count: int = 0
    history_window_count: int = 0
    maintenance_elapsed_seconds: float = 0.0
    publication_observation_failure: str | None = None


@dataclass(frozen=True, slots=True)
class CompletedRankInput:
    through: date
    values: tuple[float, ...]


@dataclass(frozen=True, slots=True)
class PublishedHistoryEntry:
    bars: tuple[DailyBar, ...]
    context: HistoryContext
    aligned_sessions: int
    learned_rank_inputs: tuple[CompletedRankInput, ...] = ()
    model_sequences: tuple[ModelPriceVolumeSequence, ...] = ()
    estimated_sessions: int = 0
    suspended_sessions: int = 0
    latest_observed_date: date | None = None
    price_anchors: tuple[HistoryPriceAnchor, ...] = ()


@dataclass(frozen=True, slots=True)
class CompletedModelInput:
    code: str
    quality: ModelHistoryQuality
    learned_rank_values: tuple[tuple[str, float], ...] = ()
    sequence: ModelPriceVolumeSequence | None = None


class PublishedHistoryCache:
    """Derived qfq feature/eligibility view with an independent full-history outcome reader."""

    def __init__(
        self,
        history: ReadPublishedHistoryUseCase,
        *,
        lookback_sessions: int,
        monotonic: Callable[[], float],
        projection_owner: SharedHistoryProjection,
        outcome_history: ReadPublishedHistoryUseCase | None = None,
        open_dates: Callable[[], tuple[date, ...]] | None = None,
        reserve_bytes: Callable[[int], bool] | None = None,
        require_input_binding: bool = False,
        learned_rank_inputs: bool = False,
        sequence_inputs: bool = False,
    ) -> None:
        if lookback_sessions < 1:
            raise ValueError("model history lookback must be positive")
        self._history = history
        self._outcome_history = outcome_history
        self._outcome_cancelled = threading.Event()
        self._monotonic = monotonic
        self._open_dates = open_dates
        self._reserve_bytes = reserve_bytes
        self._require_input_binding = require_input_binding
        self._learned_rank_inputs = learned_rank_inputs
        self._sequence_inputs = sequence_inputs
        # Shared local indicators still need MA60 even when the model uses a shorter window.
        self._model_sessions = SEQUENCE_STEPS + 1 if sequence_inputs else lookback_sessions
        self._lookback_sessions = max(61, lookback_sessions)
        self._lock = threading.RLock()
        self._manifest: PublishedHistoryManifest | None = None
        self._outcome_manifest: PublishedHistoryManifest | None = None
        self._disk_snapshot_hash: str | None = None
        self._outcome_disk_snapshot_hash: str | None = None
        self._frozen_price_source: FrozenPriceSource | None = None
        self._publication_observation_failure: str | None = None
        self._daily_pack: DailyFeaturePack | None = None
        self._entry_bytes = 0
        self._entries: dict[str, PublishedHistoryEntry] = {}
        self._universe_rows = 0
        self._covered_rows = 0
        self._error_count = 0
        self._maintenance_state = "idle"
        self._maintenance_reason: str | None = None
        self._maintenance_stage: str | None = None
        self._maintenance_completed_units = 0
        self._maintenance_total_units = 0
        self._maintenance_started_at: float | None = None
        self._maintenance_finished_at: float | None = None
        self._preview_context: PreviewContext | None = None

        self._projection_owner = projection_owner
        self._projection_owner.register(self)

    @property
    def projection_owner(self) -> SharedHistoryProjection:
        return self._projection_owner

    @property
    def history_sessions(self) -> int:
        return self._lookback_sessions

    def projection_calendar(self) -> tuple[date, ...]:
        return self._open_dates() if self._open_dates else ()

    def prepare_preview(self, context: PreviewContext | None) -> None:
        with self._lock:
            self._preview_context = context

    def initialize(self, *, cancelled: Callable[[], bool], codes: frozenset[str] | None = None) -> None:
        self._projection_owner.initialize(cancelled, codes=codes)

    def initialize_outcome_projection(self) -> None:
        if self._outcome_history is None or self._outcome_history is self._history:
            return
        try:
            outcome = self._outcome_history.manifest()
        except (OSError, RuntimeError, ValueError):
            outcome = None
        with self._lock:
            self._outcome_manifest = outcome
            self._outcome_disk_snapshot_hash = outcome.snapshot_hash if outcome else None

    def bind_outcome_manifest(self, manifest: PublishedHistoryManifest) -> None:
        if self._outcome_history is not self._history:
            return
        with self._lock:
            self._outcome_manifest = manifest
            self._outcome_disk_snapshot_hash = manifest.snapshot_hash

    def publish_history_projection(
        self,
        manifest: PublishedHistoryManifest,
        entries: dict[str, PublishedHistoryEntry],
        check: Callable[[], None],
    ) -> bool:
        size_bytes = self._reserve_projection(entries, check)
        if size_bytes is None:
            return False
        outcome = manifest if self._outcome_history is self._history else self._outcome_manifest
        with self._lock:
            self._manifest = manifest
            self._outcome_manifest = outcome
            self._outcome_disk_snapshot_hash = outcome.snapshot_hash if outcome is not None else None
            self._disk_snapshot_hash = manifest.snapshot_hash
            self._entries = entries
            self._entry_bytes = size_bytes
            self._universe_rows = len(manifest.universe_codes)
            self._covered_rows = sum(len(entry.bars) >= _RAW_RETENTION_SESSIONS for entry in entries.values())
            self._maintenance_reason = None
        return True

    def fail_history_projection(self, reason: str) -> None:
        self._record_error(reason)

    def _reserve_projection(
        self, entries: Mapping[str, PublishedHistoryEntry], check: Callable[[], None]
    ) -> int | None:
        check()
        size_bytes = 0
        for index, (code, entry) in enumerate(entries.items()):
            if index % 64 == 0:
                check()
            size_bytes += len(CanonicalJsonBytes(
                (code, replace(entry, bars=()) if self._projection_owner.accounts_shared_bars else entry)
            ))
        check()
        if self._reserve_bytes is not None and not self._reserve_bytes(size_bytes):
            self._record_error("history_preload_capacity")
            return None
        return size_bytes

    @property
    def loaded_identity(self) -> str:
        with self._lock:
            return self._manifest.snapshot_hash if self._manifest else "qfq:unavailable"

    def bind_inputs(
        self,
        observed_at: datetime,
        *,
        versions: Mapping[str, str],
        config_version: str,
    ) -> None:
        """Attach provenance to the same startup contexts; no additional history reads."""
        observed_at = observed_at.astimezone(SHANGHAI)
        with self._lock:
            if self._daily_pack is not None or not self._entries or self._manifest is None:
                return
            rows = tuple(
                _daily_row(code, entry, observed_at, {**versions, "qfq": self._manifest.snapshot_hash})
                for code, entry in sorted(self._entries.items())
                if entry.context.latest_trade_date < observed_at.date().isoformat()
                or (entry.context.latest_trade_date == observed_at.date().isoformat() and observed_at.hour >= 15)
            )
            if not rows:
                return
            codes = tuple(row.code for row in rows)
            pack = DailyFeaturePack(
                observed_at.date(),
                self._manifest.sequence,
                observed_at,
                observed_at,
                config_version,
                versions.get("trading_calendar", "calendar:unavailable"),
                rows,
                {**versions, "qfq": self._manifest.snapshot_hash},
                DataPlaneCoverageEvidence((), codes if versions.get("security_master") else (), (), ()),
            )
            # Count the full entry index as well, including rows excluded by the
            # observation cutoff. The pack adds lineage without copying bars.
            size_bytes = self._entry_bytes + len(CanonicalJsonBytes(pack))
            if self._reserve_bytes is not None and not self._reserve_bytes(size_bytes):
                self._record_error("history_input_capacity")
                return
            self._daily_pack = pack

    @property
    def input_identity(self) -> str:
        with self._lock:
            return self._daily_pack.input_identity if self._daily_pack is not None else self.loaded_identity

    def record_maintenance(
        self,
        state: str,
        reason: str | None = None,
        *,
        stage: str | None = None,
        completed_units: int | None = None,
        total_units: int | None = None,
    ) -> None:
        with self._lock:
            if state == "loading":
                if self._maintenance_started_at is None:
                    self._maintenance_started_at = self._monotonic()
                self._maintenance_finished_at = None
            elif self._maintenance_finished_at is None:
                self._maintenance_finished_at = self._monotonic()
            self._maintenance_state = state
            self._maintenance_reason = reason
            self._maintenance_stage = stage
            if completed_units is not None:
                self._maintenance_completed_units = completed_units
            if total_units is not None:
                self._maintenance_total_units = total_units

    def record_projection_observation(self) -> None:
        """Publish current read health atomically, preserving concurrent errors."""

        with self._lock:
            state = "ready" if self._manifest is not None else "unavailable"
            if self._manifest is not None and self._require_input_binding and self._daily_pack is None:
                state = "loading"
            if self._maintenance_reason is not None and (
                self._manifest is not None or self._maintenance_reason != "history_snapshot_unavailable"
            ):
                state = "failed"
            self.record_maintenance(
                state,
                self._maintenance_reason,
                stage=self._maintenance_stage,
                completed_units=self._maintenance_completed_units,
                total_units=self._maintenance_total_units,
            )

    def load(
        self,
        codes: Sequence[str],
        *,
        action_restrictions: dict[str, set[str]] | None = None,
        observed_at: datetime | None = None,
    ) -> Mapping[str, tuple[DailyBar, ...]]:
        self.require_projection()
        result = self.cached(codes, observed_at=observed_at)
        if self._open_dates is not None and observed_at is not None:
            result = self._fresh_entries(result, observed_at)
        if action_restrictions is not None:
            for code in dict.fromkeys(codes):
                if code not in result:
                    action_restrictions.setdefault(code, set()).add("history_data_pending")
        return result

    def require_projection(self) -> None:
        """Defer a realtime attempt while its first local projection is loading."""
        with self._lock:
            if self._require_input_binding and self._daily_pack is None:
                if self._maintenance_state in {"failed", "unavailable"}:
                    raise MarketDataUnavailableError(self._maintenance_reason or "history_inputs_unavailable")
                raise MarketDataPendingError(self._maintenance_reason or "history_inputs_loading")
            if self._manifest is None and (self._projection_owner.is_loading or self._maintenance_state == "loading"):
                raise MarketDataPendingError("history_projection_loading")

    def cached(
        self,
        codes: Iterable[str],
        *,
        fresh_only: bool = False,
        action_restrictions: dict[str, set[str]] | None = None,
        observed_at: datetime | None = None,
    ) -> dict[str, tuple[DailyBar, ...]]:
        requested = tuple(dict.fromkeys(codes))
        with self._lock:
            result = {code: entry.bars for code in requested if (entry := self._entries.get(code)) is not None}
        if fresh_only and self._open_dates is not None and observed_at is not None:
            result = self._fresh_entries(result, observed_at)
        if action_restrictions is not None:
            for code in requested:
                if code not in result:
                    action_restrictions.setdefault(code, set()).add("history_data_pending")
        return result

    def _fresh_entries(
        self, entries: dict[str, tuple[DailyBar, ...]], observed_at: datetime
    ) -> dict[str, tuple[DailyBar, ...]]:
        assert self._open_dates is not None
        try:
            observed_at = observed_at.astimezone(SHANGHAI)
            dates = self._open_dates()
            signal_day = self._preview_context.market_trade_date if self._preview_context else observed_at.date()
            completed = tuple(day for day in dates if day < signal_day)
            if not completed or not dates or dates[-1] < signal_day:
                return {}
        except (OSError, RuntimeError, ValueError):
            return {}
        previous, today = completed[-1].isoformat(), signal_day.isoformat()
        if self._preview_context is not None:
            # The close quote supplies D; historical factors/model windows use
            # completed sessions before D, just as in the trading-day path.
            return {code: bars for code, bars in entries.items() if bars and previous <= bars[-1].trade_date <= today}
        with self._lock:
            observed_dates = {
                code: entry.latest_observed_date.isoformat() if entry.latest_observed_date is not None else ""
                for code, entry in self._entries.items()
            }
        return {
            code: bars
            for code, bars in entries.items()
            if bars
            and (
                previous <= observed_dates.get(code, bars[-1].trade_date) < today
                or (observed_dates.get(code, bars[-1].trade_date) == today and observed_at.hour >= 15)
            )
        }

    def summaries(
        self,
        histories: Mapping[str, tuple[DailyBar, ...]],
        observed_at: datetime,
    ) -> Mapping[str, HistoryContext]:
        del observed_at
        RequireQfqHistory(histories)
        with self._lock:
            entries = dict(self._entries)
        return {
            code: entries[code].context
            if code in entries and entries[code].bars == bars
            else BuildHistoryContext(bars, lookback_sessions=self._lookback_sessions)
            for code, bars in histories.items()
            if bars
        }

    def price_bases(self, codes: Sequence[str], observed_at: datetime) -> Mapping[str, HistoryPriceBasis]:
        """Use only real paired closes for the exact previous/completed market day."""
        day = self._preview_context.market_trade_date if self._preview_context else observed_at.astimezone(SHANGHAI).date()
        try:
            dates = self._open_dates() if self._open_dates is not None else ()
        except (OSError, RuntimeError, ValueError):
            return {}
        previous = max((value for value in dates if value < day), default=None)
        if previous is None or day not in dates:
            return {}
        with self._lock:
            if self._manifest is None:
                return {}
            return {
                code: HistoryPriceBasis(
                    day, previous,
                    tuple(anchor for anchor in entry.price_anchors if anchor.trade_date in (previous, day)),
                    self._manifest.snapshot_hash,
                )
                for code in codes if (entry := self._entries.get(code)) is not None
            }

    def completed_model_inputs(self, codes: Sequence[str], observed_at: datetime) -> tuple[CompletedModelInput, ...]:
        day = (
            self._preview_context.market_trade_date
            if self._preview_context is not None
            else observed_at.astimezone(SHANGHAI).date()
        )
        with self._lock:
            manifest = self._manifest
            entries = {code: self._entries.get(code) for code in codes}
        if manifest is None:
            return tuple(
                CompletedModelInput(code, ModelHistoryQuality("history_snapshot_unavailable")) for code in entries
            )
        calendar = self._open_dates() if self._open_dates else ()
        previous = max((value for value in calendar if value < day), default=None)
        results: list[CompletedModelInput] = []
        for code, entry in entries.items():
            quality = self._history_quality(entry, manifest, day, previous)
            values = (
                next(
                    (
                        tuple(zip(LEARNED_RANK_FEATURE_IDS, candidate.values, strict=True))
                        for candidate in entry.learned_rank_inputs
                        if candidate.through == previous
                    ),
                    (),
                )
                if entry is not None and self._learned_rank_inputs
                else ()
            )
            sequence = (
                next((candidate for candidate in entry.model_sequences if candidate.dates[-1] == previous), None)
                if entry is not None and self._sequence_inputs
                else None
            )
            results.append(CompletedModelInput(code, quality, values, sequence))
        return tuple(results)

    def _history_quality(
        self,
        entry: PublishedHistoryEntry | None,
        manifest: PublishedHistoryManifest | None,
        day: date,
        previous: date | None,
    ) -> ModelHistoryQuality:
        if manifest is None:
            return ModelHistoryQuality("history_snapshot_unavailable")
        if entry is None:
            return ModelHistoryQuality("history_invalid_prices")
        failure = None
        # The feature context caps at N. Keep the N+1 alignment count so a published
        # signal day neither fills a short window nor displaces a completed session.
        latest = entry.context.latest_trade_date
        signal = day.isoformat()
        completed_sessions = entry.aligned_sessions - int(latest == signal)
        if completed_sessions < self._model_sessions:
            failure = "history_window_insufficient"
        elif latest > signal:
            failure = "history_model_date_mismatch"
        elif previous is not None and latest < previous.isoformat():
            failure = "history_model_date_mismatch"
        elif self._learned_rank_inputs and not any(item.through == previous for item in entry.learned_rank_inputs):
            failure = "history_window_insufficient" if entry.learned_rank_inputs else "history_invalid_prices"
        elif self._sequence_inputs and not any(item.dates[-1] == previous for item in entry.model_sequences):
            failure = "history_window_insufficient"
        return ModelHistoryQuality(failure, entry.estimated_sessions, entry.suspended_sessions)

    def completed_model_features(
        self, codes: Sequence[str], observed_at: datetime
    ) -> Mapping[str, tuple[tuple[str, float], ...]]:
        return {
            item.code: item.learned_rank_values
            for item in self.completed_model_inputs(codes, observed_at)
            if item.learned_rank_values
        }

    def model_history_quality(self, code: str, observed_at: datetime) -> ModelHistoryQuality:
        return self.completed_model_inputs((code,), observed_at)[0].quality

    @property
    def completed_features_enabled(self) -> bool:
        return self._learned_rank_inputs or self._sequence_inputs

    def completed_model_sequences(
        self, codes: Sequence[str], observed_at: datetime
    ) -> Mapping[str, ModelPriceVolumeSequence]:
        return {
            item.code: item.sequence
            for item in self.completed_model_inputs(codes, observed_at)
            if item.sequence is not None
        }

    def update_coverage(self, codes: Sequence[str], data_versions: Sequence[str] | None = None) -> None:
        del data_versions
        requested = tuple(dict.fromkeys(codes))
        with self._lock:
            self._universe_rows = len(requested)
            self._covered_rows = sum(
                (entry := self._entries.get(code)) is not None and len(entry.bars) >= _RAW_RETENTION_SESSIONS
                for code in requested
            )

    def observe_publication(self, cancelled: Callable[[], bool]) -> None:
        if cancelled():
            return
        try:
            identity = self._history.publication_identity(cancel_requested=cancelled)
            outcome = (
                identity if self._outcome_history is self._history
                else self._outcome_history.publication_identity(cancel_requested=cancelled)
                if self._outcome_history is not None else None
            )
        except (OSError, RuntimeError, ValueError, TypeError) as exc:
            if not cancelled():
                with self._lock:
                    self._publication_observation_failure = f"history_observation:{type(exc).__name__}"
            return
        if not cancelled():
            with self._lock:
                self._disk_snapshot_hash = identity
                self._outcome_disk_snapshot_hash = outcome
                self._publication_observation_failure = None if identity is not None else "history_publication_unavailable"

    def settlement_publication(self) -> str | None:
        """Skip this scheduler tick if startup is still publishing the input pack."""
        if not self._lock.acquire(blocking=False):
            return None
        try:
            return self._outcome_disk_snapshot_hash
        finally:
            self._lock.release()

    def confirmed_data_cutoff(self) -> date | None:
        with self._lock:
            if (self._manifest is None or self._publication_observation_failure is not None
                or self._disk_snapshot_hash != self._manifest.snapshot_hash):
                return None
            return self._manifest.data_cutoff

    def status(self) -> PublishedHistoryStatus:
        with self._lock:
            manifest = self._manifest
            return PublishedHistoryStatus(
                state="published" if manifest is not None else "unavailable",
                snapshot_hash=manifest.snapshot_hash if manifest is not None else None,
                data_cutoff=manifest.data_cutoff if manifest is not None else None,
                entries=len(self._entries),
                raw_rows=sum(len(entry.bars) for entry in self._entries.values()),
                profile_entries=len(self._entries),
                universe_rows=self._universe_rows,
                covered_rows=self._covered_rows,
                error_count=self._error_count,
                data_versions=(manifest.snapshot_hash,) if manifest is not None else (),
                out_of_order_count=0,
                maintenance_state=self._maintenance_state,
                maintenance_reason=self._maintenance_reason,
                maintenance_stage=self._maintenance_stage,
                maintenance_completed_units=self._maintenance_completed_units,
                maintenance_total_units=self._maintenance_total_units,
                disk_snapshot_hash=self._disk_snapshot_hash,
                outcome_snapshot_hash=self._outcome_manifest.snapshot_hash if self._outcome_manifest else None,
                outcome_disk_snapshot_hash=self._outcome_disk_snapshot_hash,
                publication_observation_failure=self._publication_observation_failure,
                restart_required=(
                    (manifest.snapshot_hash if manifest else None) != self._disk_snapshot_hash
                    or (self._outcome_manifest.snapshot_hash if self._outcome_manifest else None)
                    != self._outcome_disk_snapshot_hash
                ),
                estimated_history_codes=sum(entry.estimated_sessions > 0 for entry in self._entries.values()),
                suspended_history_codes=sum(entry.suspended_sessions > 0 for entry in self._entries.values()),
                history_scan_count=self._projection_owner.scan_count,
                history_window_count=self._projection_owner.window_count,
                maintenance_elapsed_seconds=(
                    max(0.0, (self._maintenance_finished_at if self._maintenance_finished_at is not None else self._monotonic()) - self._maintenance_started_at)
                    if self._maintenance_started_at is not None else 0.0
                ),
            )

    def entries(self) -> Mapping[str, PublishedHistoryEntry]:
        with self._lock:
            return dict(self._entries)

    def read_outcome_bars(
        self,
        codes: Sequence[str],
        observed_at: datetime,
    ) -> Mapping[str, tuple[OutcomeBar, ...]]:
        del observed_at
        self._check_outcome_read()
        try:
            manifest = self._outcome_manifest
            if manifest is None or self._outcome_history is None:
                return {}
            windows = self._outcome_history.read_windows(
                manifest,
                tuple(dict.fromkeys(codes)),
                sessions=self._lookback_sessions,
                check=self._check_outcome_read,
            )
        except (RuntimeError, ValueError) as exc:
            if self._outcome_cancelled.is_set():
                raise InterruptedError("outcome_history_read_cancelled") from exc
            self._record_error(type(exc).__name__)
            return {}
        self._check_outcome_read()
        return {window.code: paired for window in windows if (paired := OutcomeBars(window.cells))}

    def cancel_outcome_reads(self) -> None:
        self._outcome_cancelled.set()

    def frozen_price_source(self) -> FrozenPriceSource:
        """Pin one publication for the watch worker without changing the scoring projection."""
        if not self._lock.acquire(blocking=False):
            raise MarketDataPendingError("history_publication_pending")
        try:
            manifest, history = self._outcome_manifest, self._outcome_history
            identity = self._outcome_disk_snapshot_hash
            if history is None or identity is None:
                if (history is not None and manifest is None and self._publication_observation_failure is None
                        and self._maintenance_state in ("idle", "loading")):
                    raise MarketDataPendingError("history_snapshot_pending")
                raise MarketDataUnavailableError("history_snapshot_unavailable")
        finally:
            self._lock.release()
        cached = self._frozen_price_source
        if cached is not None and cached.snapshot_hash == identity:
            return cached
        if manifest is None or manifest.snapshot_hash != identity:
            manifest = history.manifest()
            if manifest is None or manifest.snapshot_hash != identity:
                raise MarketDataUnavailableError("history_publication_unavailable")
        source = FrozenPriceSource(
            manifest.snapshot_hash, manifest.data_cutoff, partial(self._read_frozen_prices, history, manifest),
        )
        self._frozen_price_source = source
        return source

    @staticmethod
    def _read_frozen_prices(
        history: ReadPublishedHistoryUseCase,
        manifest: PublishedHistoryManifest,
        codes: tuple[str, ...],
        signal: date,
        through: date,
        check: Callable[[], None],
    ) -> Mapping[str, FrozenSeatPrices]:
        """Read a batch of same-day seats against one verified publication."""
        end = min(through, manifest.data_cutoff)
        sessions = manifest.calendar_dates
        position = bisect_right(sessions, signal)
        if signal > end or not position or sessions[position - 1] != signal:
            return {}
        # A prioritized trained seat and a research seat can share a cache key.
        # Include the prior market session on the first read in either order.
        start = sessions[max(0, position - 2)]
        following = tuple(day for day in sessions[position:position + 5] if day <= end)
        windows = history.read_range(manifest, codes, start, end, frozen_outcomes=True, check=check)
        result = {}
        for window in windows:
            check()
            points = tuple(
                HistoryPriceAnchor(cell.trade_date, float(pair[0]), float(pair[1]))
                for cell in window.cells
                if cell.status == "complete" and (pair := _observed_paired_close(cell)) is not None
            )
            tomorrow = _tomorrow_close_window(window, signal, following[0], manifest.snapshot_hash) if following else None
            d25 = None
            if len(following) == 5:
                _, second, third, fourth, fifth = following
                d25 = _d25_close_window(window, signal, (second, third, fourth, fifth), manifest.snapshot_hash)
            result[window.code] = FrozenSeatPrices(points, tomorrow, d25)
        return result

    def read_tomorrow_close_evidence(
        self, targets: Sequence[OutcomeTarget], observed_at: datetime
    ) -> tuple[TomorrowCloseEvidence, ...]:
        return tuple(
            item
            for window, signal, (following,), publication_hash in self._read_frozen_close_windows(
                targets, observed_at, first_horizon=1, last_horizon=1
            )
            if (item := _tomorrow_close_window(window, signal, following, publication_hash)) is not None
        )

    def read_d25_close_evidence(
        self, targets: Sequence[OutcomeTarget], observed_at: datetime
    ) -> tuple[D25CloseEvidence, ...]:
        """Read the four market closes only after the last one can be observed."""
        evidence: list[D25CloseEvidence] = []
        for window, signal, dates, publication_hash in self._read_frozen_close_windows(
            targets, observed_at, first_horizon=2, last_horizon=5
        ):
            day_two, day_three, day_four, day_five = dates
            item = _d25_close_window(window, signal, (day_two, day_three, day_four, day_five), publication_hash)
            if item is not None:
                evidence.append(item)
        return tuple(evidence)

    def _read_frozen_close_windows(
        self, targets: Sequence[OutcomeTarget], observed_at: datetime, *, first_horizon: int, last_horizon: int
    ) -> Iterator[tuple[PublishedHistoryWindow, date, tuple[date, ...], str]]:
        """Pin the latest committed manifest for all seats in this settlement read."""
        self._check_outcome_read()
        history = self._outcome_history
        if history is None or not targets:
            return
        if observed_at.utcoffset() is None:
            raise ValueError("outcome_observation_time_invalid")
        manifest = self._projection_owner.read_settlement_manifest(history, self._check_outcome_read)
        if manifest is None:
            if self._outcome_disk_snapshot_hash is not None:
                raise MarketDataUnavailableError("history_snapshot_unavailable")
            return
        by_day: dict[date, list[str]] = {}
        for target in targets:
            by_day.setdefault(date.fromisoformat(target.recommend_date), []).append(target.stock_code)
        local = observed_at.astimezone(SHANGHAI)
        sessions = manifest.calendar_dates
        positions = {day: index for index, day in enumerate(sessions)}
        for signal, codes in by_day.items():
            position = positions.get(signal)
            if position is None or position + last_horizon >= len(sessions):
                continue
            following = sessions[position + first_horizon : position + last_horizon + 1]
            if local < datetime.combine(following[-1], time(15), SHANGHAI):
                continue
            for window in history.read_range(
                manifest, codes, signal, following[-1], frozen_outcomes=True, check=self._check_outcome_read
            ):
                yield window, signal, following, manifest.snapshot_hash

    def _check_outcome_read(self) -> None:
        if self._outcome_cancelled.is_set():
            raise InterruptedError("outcome_history_read_cancelled")

    def project_history_window(
        self,
        manifest: PublishedHistoryManifest,
        code: str,
        aligned: AlignedHistoryBars,
        calendar: tuple[date, ...],
        shared_bars: tuple[DailyBar, ...],
        context: HistoryContext,
    ) -> PublishedHistoryEntry:
        bars = aligned.bars[-(self._model_sessions + 1) :]
        first = date.fromisoformat(bars[0].trade_date)
        return PublishedHistoryEntry(
            bars=shared_bars,
            context=context,
            aligned_sessions=len(bars),
            learned_rank_inputs=tuple(
                CompletedRankInput(date.fromisoformat(selected[-1].trade_date), values)
                for selected in (bars, bars[:-1])
                if self._learned_rank_inputs
                and selected
                and (values := _completed_model_values(selected, calendar)) is not None
            ),
            model_sequences=_model_sequences(code, bars, calendar, manifest.snapshot_hash)
            if self._sequence_inputs
            else (),
            estimated_sessions=sum(day >= first for day in aligned.estimated_dates),
            suspended_sessions=sum(day >= first for day in aligned.suspended_dates),
            latest_observed_date=aligned.latest_observed_date,
            price_anchors=aligned.price_anchors,
        )

    def _record_error(self, reason: str) -> None:
        with self._lock:
            self._error_count += 1
            self._maintenance_reason = reason


def _tomorrow_close_window(
    window: PublishedHistoryWindow, signal: date, following: date, publication_hash: str
) -> TomorrowCloseEvidence | None:
    cells = {cell.trade_date: cell for cell in window.cells}
    start, end = cells.get(signal), cells.get(following)
    if (
        start is None or start.status != "complete" or start.unadjusted is None
        or start.unadjusted.close_price is None or end is None
    ):
        return None
    raw_close = Decimal(str(start.unadjusted.close_price))
    if end.status == "supplier_marked_suspended" and end.unadjusted is not None:
        if end.unadjusted.trading_status == "suspended":
            return TomorrowCloseEvidence(window.code, signal, following, publication_hash, raw_close, raw_close, None, True)
        return None
    start_qfq, end_qfq = start.qfq, end.qfq
    if (
        end.status != "complete" or start_qfq is None or end_qfq is None
        or start_qfq.reconstructed_from is not None or end_qfq.reconstructed_from is not None
        or start_qfq.close_price is None or end_qfq.close_price is None
    ):
        return None
    return TomorrowCloseEvidence(
        window.code, signal, following, publication_hash, raw_close,
        Decimal(str(start_qfq.close_price)), Decimal(str(end_qfq.close_price)), False,
        Decimal(str(end.unadjusted.preclose)) if end.unadjusted is not None and end.unadjusted.preclose is not None else None,
        Decimal(str(end.unadjusted.close_price)) if end.unadjusted is not None and end.unadjusted.close_price is not None else None,
    )


def _d25_close_window(
    window: PublishedHistoryWindow,
    signal: date,
    following: tuple[date, date, date, date],
    publication_hash: str,
) -> D25CloseEvidence | None:
    cells = {cell.trade_date: cell for cell in window.cells}
    start = cells.get(signal)
    if start is None or start.status != "complete":
        return None
    start_close = _observed_paired_close(start)
    if start_close is None:
        return None
    day_two, day_three, day_four, day_five = (_observed_paired_close(cells.get(day)) for day in following)
    if day_two is None or day_three is None or day_four is None or day_five is None:
        return None
    # All prices come from one pinned publication. History validates qfq basis
    # before admitting a tail or replacing the stock's full observed window.
    return D25CloseEvidence(
        window.code,
        signal,
        following,
        publication_hash,
        start_close[0],
        start_close[1],
        (day_two[1], day_three[1], day_four[1], day_five[1]),
    )


def _observed_paired_close(cell: PublishedHistoryCell | None) -> tuple[Decimal, Decimal] | None:
    if cell is None or cell.status not in ("complete", "supplier_marked_suspended"):
        return None
    raw, qfq = cell.unadjusted, cell.qfq
    if raw is None or qfq is None or qfq.reconstructed_from is not None:
        return None
    if raw.close_price is None or qfq.close_price is None:
        return None
    raw_close = Decimal(str(raw.close_price))
    qfq_close = Decimal(str(qfq.close_price))
    if not raw_close.is_finite() or not qfq_close.is_finite() or raw_close <= 0 or qfq_close <= 0:
        return None
    return raw_close, qfq_close


def _model_sequences(
    code: str, bars: tuple[DailyBar, ...], calendar: tuple[date, ...], source_identity: str
) -> tuple[ModelPriceVolumeSequence, ...]:
    sequences: list[ModelPriceVolumeSequence] = []
    for selected in (bars[-61:], bars[-62:-1]):
        if len(selected) != 61:
            continue
        end = date.fromisoformat(selected[-1].trade_date)
        dates = tuple(d for d in calendar if d <= end)[-61:]
        try:
            points = tuple(
                PriceVolumePoint(
                    date.fromisoformat(b.trade_date), b.open_price, b.high, b.low, b.close, b.volume, b.amount
                )
                for b in selected
            )
            sequences.append(
                CalculatePriceVolumeSequence(code, points, expected_dates=dates, source_identity=source_identity)
            )
        except ValueError:
            continue
    return tuple(sequences)


def _completed_model_values(bars: tuple[DailyBar, ...], open_dates: tuple[date, ...]) -> tuple[float, ...] | None:
    if len(bars) < 251:
        return None
    selected = bars[-251:]
    if any(bar.close <= 0.0 or bar.amount < 0.0 for bar in selected):
        return None
    dates = tuple(date.fromisoformat(bar.trade_date) for bar in selected)
    end = bisect_right(open_dates, dates[-1])
    expected = open_dates[max(0, end - 251):end]
    if dates != expected:
        return None
    return CalculateLearnedRankFeatures(
        tuple(LearnedRankDailyPoint(day, bar.close, bar.amount) for day, bar in zip(dates, selected, strict=True))
    )


def _daily_row(
    code: str,
    entry: PublishedHistoryEntry,
    observed_at: datetime,
    versions: Mapping[str, str],
) -> DailyFeatureRow:
    profile = entry.context.profile
    values = {
        "ma5": profile.moving_average_5d,
        "ma10": profile.moving_average_10d,
        "ma20": profile.moving_average_20d,
        "ma60": profile.moving_average_60d,
        "amihud_20d": profile.amihud_20d,
        "volatility_20d": profile.volatility_20d,
        "amount_median_20d": profile.median_amount_20d,
    }
    day = date.fromisoformat(entry.context.latest_trade_date)
    source_time = datetime.combine(day, time(15), tzinfo=SHANGHAI)
    fields = {
        name: FieldValue(
            name,
            value,
            "qfq",
            source_time,
            observed_at,
            versions["qfq"],
            versions["qfq"],
            FieldQualityState.MISSING if value is None else FieldQualityState.VALID,
        )
        for name, value in values.items()
    }
    return DailyFeatureRow(
        code,
        values,
        entry.context.sample_count,
        day,
        fields,
        security_master_version=versions.get("security_master", ""),
        history_version=versions["qfq"],
        missing_fields=tuple(name for name, value in values.items() if value is None),
    )


__all__ = ["PublishedHistoryCache", "PublishedHistoryEntry", "PublishedHistoryStatus", "CompletedModelInput"]
