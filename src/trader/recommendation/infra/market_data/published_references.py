"""Fixed startup references with publication identity checks during preload."""

import errno
import sqlite3
import threading
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import date, datetime
from types import MappingProxyType
from typing import Protocol

from trader.download.domain.prepared_reference import PreparedReference
from trader.infra.cache_contracts import CanonicalJsonBytes
from trader.infra.market_data.observations import SourceObservation
from trader.infra.market_data.source_health import ModelIndustrySourceHealth, SecurityMasterSourceHealth
from trader.recommendation.application.ports.static_reference import StaticReferenceRead
from trader.recommendation.domain.market.eligibility import HasStOrDelistingName, HistoricalStEligibilitySnapshot
from trader.recommendation.domain.market.models import Board, ModelIndustryReference
from trader.recommendation.domain.market.static import StaticIssuer, StaticMarketReference
from trader.recommendation.infra.market_data.market_cache_identity import BuildReferenceEpoch
from trader.recommendation.infra.market_data.trading_calendar import CalendarCoverage, MeasureCalendarCoverage

_REFERENCE_RETRY_SECONDS = 30.0


@dataclass(frozen=True)
class ReferencePublicationStatus:
    loaded_identity: str | None
    disk_identity: str | None
    restart_required: bool
    failure: str | None
    publication_observation_failure: str | None = None
    calendar: CalendarCoverage | None = None


class ReferenceIdentityReadPort(Protocol):
    def __call__(self, *, cancel_requested: Callable[[], bool] | None = None) -> str | None: ...


class ReferencePreloadError(RuntimeError):
    """No complete startup reference is available for binding the scoring population."""

    def __init__(self, reason: str, *, retryable: bool) -> None:
        super().__init__(reason)
        self.reason = reason
        self.retryable = retryable


@dataclass(frozen=True)
class _PendingReference:
    identity: str | None = None
    retry_at: float | None = None


class PublishedReferences:
    def __init__(
        self,
        read: Callable[[], PreparedReference | None],
        read_identity: ReferenceIdentityReadPort,
        read_industries: Callable[[datetime], tuple[SourceObservation, ...]],
        *,
        max_age_seconds: float,
        reserve_bytes: Callable[[int], bool] | None = None,
        monotonic: Callable[[], float] = time.monotonic,
    ) -> None:
        self._read = read
        self._read_identity = read_identity
        self._read_industries = read_industries
        self._max_age = max_age_seconds
        self._reserve_bytes = reserve_bytes
        self._monotonic = monotonic
        self._lock = threading.RLock()
        self._initialization_lock = threading.Lock()
        self._reference: PreparedReference | None = None
        self._static: StaticMarketReference | None = None
        self._industries: Mapping[str, ModelIndustryReference] = MappingProxyType({})
        self._industry_source_time: datetime | None = None
        self._disk_identity: str | None = None
        self._failure: str | None = "reference_not_loaded"
        self._publication_observation_failure: str | None = None
        self._pending: _PendingReference | None = _PendingReference()

    def initialize(self) -> None:
        with self._initialization_lock:
            pending = self._pending
            if pending is None or (pending.retry_at is not None and self._monotonic() < pending.retry_at):
                return
            self._initialize(pending.identity)

    def require_for_preload(self) -> None:
        """Do not let a failed read permanently bind empty static or historical inputs."""
        self.initialize()
        with self._lock:
            if self._failure is not None:
                raise ReferencePreloadError(self._failure, retryable=self._pending is not None)

    def _fail(self, reason: str, pending: _PendingReference | None = None) -> None:
        with self._lock:
            self._failure = reason
            self._pending = pending

    def _publication_changed(self, identity: str | None) -> None:
        with self._lock:
            self._disk_identity = identity
            self._fail("reference_publication_changed")

    def _initialize(self, expected: str | None) -> None:
        identity = expected
        # A cold read may race an atomic publication. A delayed retry must
        # still match the publication seen before the temporary failure.
        for _ in range(3):
            try:
                identity = self._read_identity()
                if expected is not None and identity != expected:
                    self._publication_changed(identity)
                    return
                if identity is None:
                    self._fail("reference_unavailable")
                    return
                reference = self._read()
                if reference is None:
                    self._fail("reference_unavailable")
                    return
                if reference.identity != identity:
                    if expected is not None:
                        self._publication_changed(reference.identity)
                        return
                    continue
                eligible_codes = frozenset(_admitted_st_codes(reference))
                static = _static_reference(reference)
                rows = (
                    self._read_industries(reference.checked_at)
                    if reference.industry_version and eligible_codes else ()
                )
                if any(row.data_version != reference.industry_version for row in rows):
                    continue
                rows = tuple(row for row in rows if row.subject_key in eligible_codes)
                industries = {row.subject_key: _industry(row) for row in rows}
                confirmed = self._read_identity()
                if confirmed != reference.identity:
                    if expected is not None:
                        self._publication_changed(confirmed)
                        return
                    continue
                size_bytes = len(CanonicalJsonBytes((reference, static, industries)))
                if self._reserve_bytes is not None and not self._reserve_bytes(size_bytes):
                    self._fail("reference_preload_capacity")
                    return
            except (OSError, RuntimeError, ValueError, TypeError, sqlite3.Error) as exc:
                retry = None
                if _temporary_read_error(exc):
                    retry = _PendingReference(identity, self._monotonic() + _REFERENCE_RETRY_SECONDS)
                self._fail(f"reference_{type(exc).__name__}", retry)
                return
            with self._lock:
                self._reference, self._static = reference, static
                self._industries = MappingProxyType(industries)
                self._industry_source_time = min((row.source_time for row in rows), default=None)
                self._disk_identity = reference.identity
                self._failure = None
                self._pending = None
            return
        self._fail("reference_publication_changed")

    def reference(self) -> PreparedReference | None:
        with self._lock:
            return self._reference

    def historical_st_eligibility(self) -> HistoricalStEligibilitySnapshot:
        reference = self.reference()
        codes = _admitted_st_codes(reference) if reference else ()
        if reference is None or not codes:
            return HistoricalStEligibilitySnapshot.unavailable()
        admitted = frozenset(codes)
        unknown_codes = tuple(
            item.code for item in reference.st_evidence if item.status == "unknown" and item.code in admitted
        )
        return HistoricalStEligibilitySnapshot.ready(reference.identity, codes, unknown_codes=unknown_codes)

    def status(self, *, measured_at: datetime | None = None) -> ReferencePublicationStatus:
        with self._lock:
            loaded = self._reference.identity if self._reference else None
            return ReferencePublicationStatus(
                loaded,
                self._disk_identity,
                loaded != self._disk_identity,
                self._failure,
                self._publication_observation_failure,
                MeasureCalendarCoverage(self._reference, measured_at)
                if self._reference is not None and measured_at is not None else None,
            )

    def observe_publication(self, cancelled: Callable[[], bool]) -> None:
        if cancelled():
            return
        with self._lock:
            # A pending startup attempt owns its own identity reads and retry deadline.
            if self._pending is not None:
                return
        try:
            identity = self._read_identity(cancel_requested=cancelled)
        except (OSError, RuntimeError, ValueError, TypeError, sqlite3.Error) as exc:
            if not cancelled():
                with self._lock:
                    self._publication_observation_failure = f"reference_observation:{type(exc).__name__}"
            return
        if not cancelled():
            with self._lock:
                self._disk_identity = identity
                self._publication_observation_failure = None if identity is not None else "reference_publication_unavailable"

    def model_industries(self, codes: Sequence[str]) -> Mapping[str, ModelIndustryReference]:
        with self._lock:
            return MappingProxyType({code: self._industries[code] for code in codes if code in self._industries})

    def versions(self) -> Mapping[str, str]:
        reference = self.reference()
        if reference is None:
            return MappingProxyType({})
        versions = {"security_master": reference.identity, "trading_calendar": reference.identity}
        if reference.industry_version:
            versions["model_industry"] = reference.industry_version
        return MappingProxyType(versions)

    def static_reference(self) -> StaticReferenceRead:
        with self._lock:
            return StaticReferenceRead(
                self._static, BuildReferenceEpoch(self.versions()), self._failure is not None, self._max_age
            )

    def security_observations(self) -> tuple[SourceObservation, ...]:
        reference = self.reference()
        if reference is None:
            return ()
        return tuple(
            SourceObservation(
                source="exchange_security_master",
                subject_key=item.code,
                observed_at=reference.checked_at,
                source_time=reference.checked_at,
                received_at=reference.checked_at,
                effective_at=reference.checked_at,
                data_version=reference.identity,
                fields={
                    "name": item.name,
                    "board": item.board,
                    "listing_date": item.listed_on.isoformat(),
                    "exchange": item.exchange,
                },
                missing_reasons={},
                payload_hash=item.content_hash,
                status="success",
                error_code=None,
            )
            for item in reference.official_universe
        )

    def security_master_health(self) -> SecurityMasterSourceHealth:
        reference = self.reference()
        rows = len(reference.official_universe) if reference else 0
        return SecurityMasterSourceHealth(
            True,
            0,
            0,
            0,
            0,
            0,
            None,
            None,
            None,
            self._failure,
            rows,
            rows,
            reference.checked_at if reference else None,
            0.0,
        )

    def model_industry_health(self) -> ModelIndustrySourceHealth:
        return ModelIndustrySourceHealth(
            snapshot_rows=len(self._industries),
            last_error=None if self._industries else "industry_unavailable",
            last_source_time=self._industry_source_time,
        )

    def model_industry_reference_rows(self) -> int:
        return len(self._industries)


def _temporary_read_error(exc: Exception) -> bool:
    if isinstance(exc, OSError):
        if isinstance(exc, (FileNotFoundError, PermissionError, IsADirectoryError, NotADirectoryError)):
            return False
        return exc.errno in {None, errno.EAGAIN, errno.EBUSY, errno.EINTR, errno.EIO, errno.ETIMEDOUT}
    # The download adapters wrap SQLite errors in ValueError or RuntimeError.
    cause = exc if isinstance(exc, sqlite3.OperationalError) else exc.__cause__
    return isinstance(cause, sqlite3.OperationalError) and str(cause) in {
        "database is locked", "database table is locked", "database schema is locked",
    }


def _static_reference(reference: PreparedReference) -> StaticMarketReference:
    records = tuple(
        StaticIssuer(
            item.code,
            item.name,
            Board(item.board),
            item.exchange,
            item.listed_on,
            evidence.status == "ever_st" or HasStOrDelistingName(item.name),
            False,
        )
        for item, evidence in zip(reference.official_universe, reference.st_evidence, strict=True)
    )
    return StaticMarketReference(records, reference.identity, reference.checked_at)


def _admitted_st_codes(reference: PreparedReference) -> tuple[str, ...]:
    return tuple(item.code for item in reference.eligible_universe if not HasStOrDelistingName(item.name))


def _industry(row: SourceObservation) -> ModelIndustryReference:
    fields = row.fields
    names = (
        "model_industry",
        "model_industry_classification",
        "model_industry_effective_date",
        "model_industry_source",
        "model_industry_data_version",
    )
    values = tuple(fields.get(name) for name in names)
    if not all(isinstance(value, str) and value for value in values):
        raise ValueError("industry_publication_invalid")
    return ModelIndustryReference(
        str(values[0]),
        str(values[1]),
        date.fromisoformat(str(values[2])),
        str(values[3]),
        str(values[4]),
    )


__all__ = [
    "PublishedReferences",
    "ReferencePublicationStatus",
    "ReferenceIdentityReadPort",
    "ReferencePreloadError",
]
