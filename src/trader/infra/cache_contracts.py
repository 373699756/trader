"""Stable cache identities and application-owned cache contracts."""

from __future__ import annotations

import json
import math
from collections.abc import Callable, Mapping
from dataclasses import dataclass, fields, is_dataclass
from datetime import date, datetime
from decimal import Decimal
from enum import Enum
from functools import lru_cache
from types import MappingProxyType
from typing import Any, Generic, Protocol, TypeAlias, TypeVar, cast

CacheRequestValue: TypeAlias = str | int | float | bool | None | tuple["CacheRequestValue", ...]
CacheRequestKey: TypeAlias = tuple[tuple[str, CacheRequestValue], ...]

_T = TypeVar("_T")

SLOW_DATASETS = frozenset(
    {
        "security_master_calendar",
    }
)


@dataclass(frozen=True)
class CacheDatasetPolicy:
    refresh_ttl_seconds: float | None
    action_max_age_seconds: float | None
    cadence_task: str | None
    action_max_age_multiplier: float | None
    negative_ttl_seconds: float
    capacity: int
    group: str
    persisted: bool

    def __post_init__(self) -> None:
        self._validate_timing()
        self._validate_limits()

    def _validate_timing(self) -> None:
        cadence_fields = (self.cadence_task, self.action_max_age_multiplier)
        if (cadence_fields[0] is None) != (cadence_fields[1] is None):
            raise ValueError("cadence cache policy must define both cadence fields")
        if self.cadence_task is None:
            self._validate_fixed_timing()
        else:
            self._validate_cadence_timing()

    def _validate_fixed_timing(self) -> None:
        if self.refresh_ttl_seconds is not None and self.refresh_ttl_seconds <= 0:
            raise ValueError("cache refresh TTL must be positive")
        if self.action_max_age_seconds is not None and self.action_max_age_seconds <= 0:
            raise ValueError("cache action age must be positive")
        if self.action_max_age_seconds is not None and self.refresh_ttl_seconds is not None:
            if self.action_max_age_seconds < self.refresh_ttl_seconds:
                raise ValueError("cache action age cannot be smaller than refresh TTL")
        if self.refresh_ttl_seconds is None:
            raise ValueError("non-cadence cache policy requires refresh TTL")
        if self.action_max_age_seconds is None:
            raise ValueError("non-cadence cache policy requires action age")

    def _validate_cadence_timing(self) -> None:
        if self.refresh_ttl_seconds is not None:
            raise ValueError("cadence cache policy cannot define a fixed refresh TTL")
        if self.action_max_age_seconds is not None:
            raise ValueError("cadence cache policy cannot define a fixed action age")
        if self.action_max_age_multiplier is not None and self.action_max_age_multiplier < 1:
            raise ValueError("cache action age multiplier must be at least one")

    def _validate_limits(self) -> None:
        if self.negative_ttl_seconds <= 0:
            raise ValueError("cache negative TTL must be positive")
        if self.capacity <= 0:
            raise ValueError("cache capacity must be positive")
        if not self.group:
            raise ValueError("cache group must not be empty")


@dataclass(frozen=True)
class CacheGroupPolicy:
    max_bytes: int

    def __post_init__(self) -> None:
        if self.max_bytes <= 0:
            raise ValueError("cache group byte limit must be positive")


@dataclass(frozen=True)
class CachePolicy:
    datasets: Mapping[str, CacheDatasetPolicy]
    groups: Mapping[str, CacheGroupPolicy]
    unallocated_bytes: int
    total_bytes: int
    runtime_reserve_bytes: int
    pool_total_bytes: int
    estimator: str

    def __post_init__(self) -> None:
        if self.estimator != "canonical_json_utf8":
            raise ValueError("cache estimator must be canonical_json_utf8")
        dataset_copy = dict(self.datasets)
        group_copy = dict(self.groups)
        if not dataset_copy or not group_copy:
            raise ValueError("cache policy requires datasets and groups")
        if any(policy.group not in group_copy for policy in dataset_copy.values()):
            raise ValueError("cache dataset references an unknown group")
        if {policy.group for policy in dataset_copy.values()} != set(group_copy):
            raise ValueError("cache groups must have active datasets")
        allocated = sum(group.max_bytes for group in group_copy.values())
        if self.unallocated_bytes < 0 or allocated + self.unallocated_bytes != self.total_bytes:
            raise ValueError("cache group limits and unallocated bytes must sum to total_bytes")
        if self.runtime_reserve_bytes <= 0 or self.pool_total_bytes != self.total_bytes + self.runtime_reserve_bytes:
            raise ValueError("cache pools and runtime reserve must sum to pool_total_bytes")
        object.__setattr__(self, "datasets", MappingProxyType(dataset_copy))
        object.__setattr__(self, "groups", MappingProxyType(group_copy))


@dataclass(frozen=True)
class CacheIdentity:
    dataset: str
    source: str
    subject_key: str
    request_key: CacheRequestKey
    trade_date: str
    phase: str
    source_contract_version: str | None
    config_version: str

    def __post_init__(self) -> None:
        values = (
            self.dataset,
            self.source,
            self.subject_key,
            self.trade_date,
            self.phase,
            self.config_version,
        )
        if any(not value.strip() for value in values):
            raise ValueError("cache identity fields must not be empty")
        if self.source_contract_version is not None and not self.source_contract_version.strip():
            raise ValueError("source contract must be nonempty when supplied")


@dataclass(frozen=True)
class CacheIdentitySpec:
    dataset: str
    source: str
    subject_key: str
    request: Mapping[str, object]
    trade_date: str
    phase: str
    source_contract_version: str | None
    config_version: str


@dataclass(frozen=True)
class CacheStats:
    entries: int
    capacity: int
    hit: int
    miss: int
    refresh_due_hit: int
    stale_hit: int
    degraded_hit: int
    negative_hit: int
    refresh: int
    eviction: int
    load_error: int
    estimated_bytes: int

    @property
    def hit_rate(self) -> float:
        total = self.hit + self.miss
        return self.hit / total if total else 0.0


@dataclass(frozen=True)
class CacheStatus:
    datasets: Mapping[str, Mapping[str, CacheStats]]

    def __post_init__(self) -> None:
        object.__setattr__(
            self,
            "datasets",
            MappingProxyType({dataset: MappingProxyType(dict(sources)) for dataset, sources in self.datasets.items()}),
        )


@dataclass(frozen=True)
class CacheLookup(Generic[_T]):
    value: _T | None
    state: str
    data_version: str | None
    source_time: datetime | None
    error_code: str | None = None
    retry_suppressed: bool = False


class BoundedCache(Protocol, Generic[_T]):
    def get(self, identity: CacheIdentity) -> CacheLookup[_T] | None: ...

    def put(
        self,
        identity: CacheIdentity,
        value: _T,
        *,
        data_version: str,
        source_time: datetime,
        received_at: datetime | None = None,
    ) -> bool: ...

    def put_negative(self, identity: CacheIdentity, *, error_code: str) -> bool: ...

    def coalesce(self, identity: CacheIdentity, loader: Callable[[], _T]) -> _T: ...

    def is_actionable(self, identity: CacheIdentity, source_time: datetime) -> bool: ...

    def status(self) -> CacheStatus: ...

    def stop(self, *, wait: bool = True, timeout_seconds: float | None = None) -> object: ...


def BuildCacheIdentity(spec: CacheIdentitySpec) -> CacheIdentity:
    normalized_phase = "all_day" if spec.dataset in SLOW_DATASETS else NormalizeCachePhase(spec.phase)
    return CacheIdentity(
        dataset=spec.dataset,
        source=spec.source,
        subject_key=spec.subject_key,
        request_key=RequestKey(spec.request),
        trade_date=spec.trade_date,
        phase=normalized_phase,
        source_contract_version=spec.source_contract_version,
        config_version=spec.config_version,
    )


def NormalizeCachePhase(phase: str) -> str:
    return phase.strip().lower()


def RequestKey(request: Mapping[str, object]) -> CacheRequestKey:
    return tuple((key, _request_value(value)) for key, value in sorted(_normalize_request(request).items()))


def _request_value(value: object) -> CacheRequestValue:
    if isinstance(value, (Decimal, date, Enum)):
        return _request_coordinate(value)
    if isinstance(value, Mapping):
        return ("mapping", tuple((str(key), _request_value(item)) for key, item in sorted(value.items())))
    if isinstance(value, (tuple, list)):
        return ("sequence", tuple(_request_value(item) for item in value))
    return _request_scalar(value)


def _request_scalar(value: object) -> CacheRequestValue:
    if value is None:
        return ("null", None)
    if isinstance(value, bool):
        return ("bool", value)
    if isinstance(value, int):
        return ("int", value)
    if isinstance(value, float):
        if not math.isfinite(value):
            raise ValueError("cache request numbers must be finite")
        return ("float", value)
    if isinstance(value, str):
        return ("str", value)
    raise TypeError("unsupported cache request value")


def _request_coordinate(value: Decimal | date | Enum) -> CacheRequestValue:
    if isinstance(value, Decimal):
        if not value.is_finite():
            raise ValueError("cache request decimals must be finite")
        return ("decimal", format(value, "f"))
    if isinstance(value, datetime):
        if value.tzinfo is None or value.utcoffset() is None:
            raise ValueError("cache request datetime must be timezone-aware")
        return ("datetime", value.isoformat())
    if isinstance(value, date):
        return ("date", value.isoformat())
    if isinstance(value, Enum):
        return ("enum", _request_value(value.value))
    raise TypeError("unsupported cache request value")


def _normalize_request(request: Mapping[str, object]) -> dict[str, object]:
    normalized: dict[str, object] = {}
    for key, value in request.items():
        if key in {"codes", "fields"} and isinstance(value, (tuple, list, set, frozenset)):
            normalized[key] = sorted({str(item) for item in value})
        elif isinstance(value, Mapping):
            normalized[key] = _normalize_request(value)
        else:
            normalized[key] = value
    return normalized


def CanonicalJsonBytes(value: object) -> bytes:
    return json.dumps(
        value,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
        cls=_CanonicalJsonEncoder,
    ).encode("utf-8")


class _CanonicalJsonEncoder(json.JSONEncoder):
    def default(self, value: object) -> object:
        encoded: object
        if isinstance(value, Decimal):
            if not value.is_finite():
                raise ValueError("canonical JSON decimals must be finite")
            encoded = format(value, "f")
        elif isinstance(value, datetime):
            if value.tzinfo is None or value.utcoffset() is None:
                raise ValueError("canonical JSON datetime must be timezone-aware")
            encoded = value.isoformat()
        elif isinstance(value, date):
            encoded = value.isoformat()
        elif isinstance(value, Enum):
            encoded = value.value
        elif isinstance(value, Mapping):
            encoded = {str(key): item for key, item in value.items()}
        elif isinstance(value, (set, frozenset)):
            encoded = sorted(value, key=CanonicalJsonBytes)
        elif is_dataclass(value) and not isinstance(value, type):
            encoded = {name: getattr(value, name) for name in _canonical_field_names(type(value))}
        else:
            raise TypeError(f"unsupported canonical JSON value: {type(value).__name__}")
        return encoded


@lru_cache(maxsize=32)
def _canonical_field_names(value_type: type[Any]) -> tuple[str, ...]:
    return tuple(field.name for field in fields(value_type))


def FreezeCacheValue(value: _T) -> _T:
    if isinstance(value, Mapping):
        frozen = MappingProxyType({str(key): FreezeCacheValue(item) for key, item in value.items()})
        return cast(_T, frozen)
    if isinstance(value, list):
        return cast(_T, tuple(FreezeCacheValue(item) for item in value))
    if isinstance(value, tuple):
        return cast(_T, tuple(FreezeCacheValue(item) for item in value))
    if isinstance(value, set):
        return cast(_T, frozenset(FreezeCacheValue(item) for item in value))
    return value


__all__ = [
    "BoundedCache",
    "CacheDatasetPolicy",
    "CacheGroupPolicy",
    "CacheIdentity",
    "CacheIdentitySpec",
    "CacheLookup",
    "CachePolicy",
    "CacheStats",
    "CacheStatus",
    "SLOW_DATASETS",
    "BuildCacheIdentity",
    "CanonicalJsonBytes",
    "FreezeCacheValue",
    "NormalizeCachePhase",
    "RequestKey",
]
