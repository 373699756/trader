"""Typed boundaries used by the independent scheduler runtime."""

from __future__ import annotations

import re
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import date, datetime
from typing import Literal, Protocol
from zoneinfo import ZoneInfo

from trader.infra.shutdown import ShutdownDeadline, ShutdownStep
from trader.recommendation.application.ports.clock import TradingCalendarPort
from trader.recommendation.application.ports.read_only_queries import InputQualityStatus, ResearchAuditIdentity
from trader.recommendation.application.runtime.cadence import PipelineTask
from trader.recommendation.application.runtime.round_inputs import ProfileRoundInputs
from trader.recommendation.application.runtime.trading_session import SessionLease
from trader.recommendation.domain.publication.freeze_identity import FreezeIdentity, FreezeOverlay, ScoredFreeze
from trader.recommendation.domain.publication.models import Strategy
from trader.recommendation.domain.publication.preview import PreviewContext

_SHANGHAI = ZoneInfo("Asia/Shanghai")
_IDENTITY = re.compile(r"^[a-zA-Z0-9_.:-]{1,200}$")


@dataclass(frozen=True)
class SharedDeepSeekRuntimeContract:
    daily_physical_limit: int
    shared_cache: bool
    shared_single_flight: bool

    def __post_init__(self) -> None:
        if self.daily_physical_limit != 168:
            raise ValueError("DeepSeek daily physical limit must remain 168")
        if not self.shared_cache or not self.shared_single_flight:
            raise ValueError("DeepSeek cache and single-flight must be shared")


@dataclass(frozen=True)
class CycleRequest:
    strategy: Strategy
    trade_date: date
    observed_at: datetime
    phase: str
    sequence: int
    input_version: str
    allow_review: bool
    review_deadline: datetime
    session: SessionLease | None = None
    preview_context: PreviewContext | None = field(default=None, kw_only=True)
    round_started_monotonic: float | None = field(default=None, kw_only=True)
    round_deadline_monotonic: float | None = field(default=None, kw_only=True)

    def __post_init__(self) -> None:
        _require_shanghai(self.observed_at, "cycle observed_at")
        _require_shanghai(self.review_deadline, "cycle review_deadline")
        if self.observed_at.date() != self.trade_date:
            raise ValueError("cycle observation must match its trade date")
        if self.sequence < 1:
            raise ValueError("cycle sequence must be positive")
        if _IDENTITY.fullmatch(self.phase) is None or _IDENTITY.fullmatch(self.input_version) is None:
            raise ValueError("cycle phase and input version must be stable identities")


@dataclass(frozen=True)
class PipelineTaskRequest:
    task: PipelineTask
    observed_at: datetime
    selected_codes: tuple[str, ...] = ()
    session: SessionLease | None = None
    preview_context: PreviewContext | None = field(default=None, kw_only=True)
    round_deadline: datetime | None = field(default=None, kw_only=True)
    round_inputs: ProfileRoundInputs | None = field(default=None, kw_only=True)

    def __post_init__(self) -> None:
        _require_shanghai(self.observed_at, "pipeline task observed_at")
        object.__setattr__(self, "selected_codes", _normalize_codes(self.selected_codes))


@dataclass(frozen=True)
class RefreshOutcome:
    task: PipelineTask
    changed: bool
    data_version: str
    changed_codes: tuple[str, ...]
    completed_at: datetime
    used_fallback: bool

    def __post_init__(self) -> None:
        normalized_version = self.data_version.strip()
        if _IDENTITY.fullmatch(normalized_version) is None:
            raise ValueError("refresh data version must be a stable identity")
        _require_shanghai(self.completed_at, "refresh completed_at")
        normalized_codes = _normalize_codes(self.changed_codes)
        if normalized_codes != self.changed_codes:
            raise ValueError("refresh changed codes must be unique normalized codes")
        if not self.changed and normalized_codes:
            raise ValueError("unchanged refresh cannot declare changed codes")
        object.__setattr__(self, "data_version", normalized_version)


@dataclass(frozen=True)
class ResearchIntent:
    strategy: Strategy
    trade_date: date
    priority_codes: tuple[str, ...]
    candidate_codes: tuple[str, ...]

    def __post_init__(self) -> None:
        if self.strategy not in {Strategy.TOMORROW, Strategy.D25}:
            raise ValueError("research intent requires a scored strategy")
        priority = _normalize_codes(self.priority_codes)
        candidates = _normalize_codes(self.candidate_codes)
        if not set(priority).issubset(candidates):
            raise ValueError("research priority codes must belong to the candidate set")
        object.__setattr__(self, "priority_codes", priority)
        object.__setattr__(self, "candidate_codes", candidates)


@dataclass(frozen=True)
class ResearchRuntimeStatus:
    state: str = "stopped"
    trade_date: str | None = None
    tracked_strategies: int = 0
    tracked_output_codes: int = 0


class DataRefreshUnavailableError(RuntimeError):
    """A refresh failed while the last valid data plane remained readable."""


class DataRefreshPendingError(DataRefreshUnavailableError):
    """A refresh is waiting for a local dependency and has not failed."""


@dataclass(frozen=True, slots=True)
class HeadInputFailure:
    strategy: Strategy
    reason: str


class FreezeUnavailableError(RuntimeError):
    """A local freeze could not be produced from the retained data plane."""


class ReviewUnavailableError(RuntimeError):
    """The shared DeepSeek path failed and the local freeze must remain current."""


class SealUnavailableError(RuntimeError):
    """A freeze attempt failed without changing an existing formal record."""


class SettlementUnavailableError(RuntimeError):
    """Background settlement failed without changing current freezes."""


class TradingCalendarUnavailableError(RuntimeError):
    """The trading session cannot be trusted until the calendar recovers."""


class DataRefreshPort(Protocol):
    def prepare_preview(self, context: PreviewContext) -> None: ...

    def refresh_task(self, request: PipelineTaskRequest) -> RefreshOutcome: ...

    def refresh(self, request: CycleRequest) -> None: ...

    def refresh_round_heads(self, requests: tuple[CycleRequest, ...]) -> tuple[HeadInputFailure, ...]: ...

    def release_scoring_input(self, request: CycleRequest) -> None: ...


class FreezeBuilderPort(Protocol):
    def input_quality_status(self) -> tuple[InputQualityStatus, ...]: ...

    def has_local_draft(self, strategy: Strategy, trade_date: date) -> bool: ...

    def build_local(self, request: CycleRequest) -> FreezeIdentity | None: ...

    def initial_overlay(self, freeze: ScoredFreeze) -> FreezeOverlay: ...

    def refreshed_overlay(
        self,
        freeze: ScoredFreeze,
        request: CycleRequest,
        previous: FreezeOverlay | None,
    ) -> FreezeOverlay | None: ...

    def research_audit_factory(self, version: str) -> Callable[[], ResearchAuditIdentity | None]: ...

    def research_intent(self, freeze: ScoredFreeze) -> ResearchIntent: ...


class ResearchRuntimePort(Protocol):
    def start(self) -> bool: ...

    def stop(
        self,
        *,
        wait: bool,
        deadline: ShutdownDeadline | None = None,
    ) -> ShutdownStep: ...

    def observe(self, intent: ResearchIntent, request: CycleRequest) -> bool: ...

    def wait_until_idle(self, timeout_seconds: float) -> bool: ...

    def status(self) -> ResearchRuntimeStatus: ...


class ResearchRuntimeFactoryPort(Protocol):
    def __call__(self) -> ResearchRuntimePort: ...


class DeepSeekUpgradePort(Protocol):
    @property
    def runtime_contract(self) -> SharedDeepSeekRuntimeContract: ...

    def build_hybrid(self, local: ScoredFreeze, request: CycleRequest) -> ScoredFreeze | None: ...


class FreezePort(Protocol):
    def retry_pending_restores(self, trade_date: date) -> tuple[Strategy, ...]:
        """Read failed startup records once and return the strategies still awaiting retry."""
        ...

    def freeze(
        self,
        strategy: Strategy,
        at: datetime,
        current: FreezeIdentity | None,
    ) -> bool:
        """Return whether a formal record was committed or restored."""
        ...

    def freeze_close_fallback(
        self,
        strategy: Strategy,
        at: datetime,
        current: ScoredFreeze,
        *,
        recovery_path: Literal["current", "close_rebuild"],
        official_close_version: str,
    ) -> bool:
        """Return whether close recovery committed or restored a formal record."""
        ...


class SettlementPort(Protocol):
    def settle(self, at: datetime) -> None: ...


def _require_shanghai(value: datetime, label: str) -> None:
    if (
        value.tzinfo is None
        or value.utcoffset() is None
        or not (isinstance(value.tzinfo, ZoneInfo) and value.tzinfo.key == _SHANGHAI.key)
    ):
        raise ValueError(f"{label} must use Asia/Shanghai")


def _normalize_codes(values: tuple[str, ...]) -> tuple[str, ...]:
    normalized = tuple(dict.fromkeys(values))
    if any(len(code) != 6 or not code.isdigit() for code in normalized):
        raise ValueError("research intent codes must be six digits")
    return normalized


__all__ = [
    "SharedDeepSeekRuntimeContract",
    "CycleRequest",
    "DataRefreshPort",
    "DataRefreshUnavailableError",
    "DataRefreshPendingError",
    "FreezeBuilderPort",
    "FreezeUnavailableError",
    "HeadInputFailure",
    "DeepSeekUpgradePort",
    "FreezePort",
    "SealUnavailableError",
    "PipelineTaskRequest",
    "RefreshOutcome",
    "ReviewUnavailableError",
    "ResearchIntent",
    "ResearchRuntimeFactoryPort",
    "ResearchRuntimePort",
    "ResearchRuntimeStatus",
    "SettlementPort",
    "SettlementUnavailableError",
    "TradingCalendarUnavailableError",
    "TradingCalendarPort",
]
