"""Minimal market, quote, research and history ports."""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from types import MappingProxyType
from typing import Protocol

from trader.recommendation.application.pipeline.stage_output import PipelineStageOutput
from trader.recommendation.application.ports.json_values import JsonObject
from trader.recommendation.domain.evidence.pipeline import PIPELINE_STAGES, PipelineStage, PipelineStageSnapshot
from trader.recommendation.domain.market.data_plane import MarketDataPlaneSnapshot as _MarketDataPlaneSnapshot
from trader.recommendation.domain.market.eligibility import IssuerEligibilityBatch, IssuerEligibilityReason
from trader.recommendation.domain.market.models import FeatureSnapshot, MarketQuote
from trader.recommendation.domain.market.refresh import IntradayRefreshResult
from trader.recommendation.domain.publication.preview import PreviewContext

# Admission of a directed response is distinct from the shorter live-price display threshold.
LONG_QUOTE_OBSERVATION_LIMIT_SECONDS = 300.0


class MarketDataUnavailableError(RuntimeError):
    """No usable current or cached market data is available."""


class MarketDataPendingError(MarketDataUnavailableError):
    """A local input is still loading and the current task must retry."""


class MarketDataDeadlineExceededError(MarketDataUnavailableError):
    """A deadline-bound market-data operation exhausted its budget."""


class DataPlaneReadPort(Protocol):
    def snapshot(self) -> _MarketDataPlaneSnapshot: ...


class MarketDataNoDataError(RuntimeError):
    """A valid provider response contained no usable data."""


class MarketDataFailedError(RuntimeError):
    """A provider transport or protocol operation failed."""

    def __init__(self, vendor: str, error: str) -> None:
        super().__init__(f"{vendor}: {error}")
        self.vendor = vendor
        self.error = error


@dataclass(frozen=True)
class MarketSnapshotMetadata:
    merge_epoch: str = ""
    market_epoch: str = ""
    reference_epoch: str = ""
    source_versions: Mapping[str, str] = field(default_factory=lambda: MappingProxyType({}))
    field_sources: Mapping[str, Mapping[str, str]] = field(default_factory=lambda: MappingProxyType({}))
    conflicts: tuple[str, ...] = ()
    missing_reasons: Mapping[str, str] = field(default_factory=lambda: MappingProxyType({}))
    degraded_reasons: tuple[str, ...] = ()
    observed_at: datetime | None = None
    reference_versions: Mapping[str, str] = field(default_factory=lambda: MappingProxyType({}))
    source_ages_seconds: Mapping[str, float] = field(default_factory=lambda: MappingProxyType({}))
    failure_categories: tuple[str, ...] = ()
    status: str = "missing"

    def __post_init__(self) -> None:
        if self.status != "missing" and not self.merge_epoch:
            raise ValueError("market snapshot merge_epoch must not be empty")
        if self.status != "missing" and not self.market_epoch:
            object.__setattr__(self, "market_epoch", self.merge_epoch)
        if self.status != "missing" and not self.reference_epoch:
            object.__setattr__(self, "reference_epoch", "reference:unknown")
        object.__setattr__(self, "source_versions", MappingProxyType(dict(self.source_versions)))
        object.__setattr__(
            self,
            "field_sources",
            MappingProxyType({code: MappingProxyType(dict(fields)) for code, fields in self.field_sources.items()}),
        )
        object.__setattr__(self, "missing_reasons", MappingProxyType(dict(self.missing_reasons)))
        object.__setattr__(self, "reference_versions", MappingProxyType(dict(self.reference_versions)))
        object.__setattr__(self, "source_ages_seconds", MappingProxyType(dict(self.source_ages_seconds)))
        object.__setattr__(self, "failure_categories", tuple(sorted(set(self.failure_categories))))


@dataclass(frozen=True, slots=True)
class FullMarketQuotes:
    """One shared read, including route failures that have no winning quote."""

    quotes: tuple[MarketQuote, ...]
    failed_sources: frozenset[str] = frozenset()
    used_fallback: bool = False


@dataclass(frozen=True, slots=True)
class TargetedQuotes:
    """A retained price can coexist with a failed refresh and a new issuer warning."""

    quotes: tuple[MarketQuote, ...]
    failed_codes: frozenset[str] = frozenset()
    quote_exclusions: frozenset[str] = field(default=frozenset(), kw_only=True)


@dataclass(frozen=True)
class FullMarketFeatureBatch:
    """One immutable full-market read and its level-one eligibility result."""

    features: tuple[FeatureSnapshot, ...]
    issuer_eligibility: IssuerEligibilityBatch
    static_stages: tuple[PipelineStageSnapshot, ...]
    dynamic_stage: PipelineStageOutput[FeatureSnapshot]
    raw_quotes: tuple[MarketQuote, ...] = ()
    used_fallback: bool = False
    issuer_exclusions: tuple[tuple[str, IssuerEligibilityReason], ...] = field(default=(), kw_only=True)

    def __post_init__(self) -> None:
        codes = tuple(item.quote.code for item in self.features)
        if len(codes) != len(set(codes)):
            raise ValueError("full-market feature batch codes must be unique")
        if len(codes) > self.issuer_eligibility.eligible_count:
            raise ValueError("full-market features exceed the level-one eligible population")
        if self.features != self.dynamic_stage.records:
            raise ValueError("market features must be the actual dynamic-stage output")
        dynamic = self.dynamic_stage.snapshot
        if dynamic.stage is not PipelineStage.DYNAMIC_MARKET:
            raise ValueError("market batch requires an actual dynamic collection stage")
        if tuple(item.stage for item in self.static_stages) != PIPELINE_STAGES[:2]:
            raise ValueError("full-market batches require actual ordered static stages")
        if any(
            left.output_batch_id != right.input_batch_id or left.output_count != right.input_count
            for left, right in zip(self.static_stages, self.static_stages[1:], strict=False)
        ):
            raise ValueError("static stage handoffs must be continuous")
        if self.static_stages[-1].output_count != self.issuer_eligibility.eligible_count:
            raise ValueError("static filter output must match the eligible population")
        if self.static_stages[-1].input_count != self.issuer_eligibility.input_count:
            raise ValueError("static filter input must match the eligibility batch")
        if (
            dynamic.input_batch_id != self.static_stages[-1].output_batch_id
            or dynamic.input_count != self.static_stages[-1].output_count
        ):
            raise ValueError("dynamic collection must consume the static filter output")


class FullMarketReaderPort(Protocol):
    def fetch_market_feature_batch(
        self, observed_at: datetime, *, force: bool = False, deadline: datetime | None = None
    ) -> FullMarketFeatureBatch: ...

    def fetch_market_features(
        self, observed_at: datetime, *, force: bool = False, deadline: datetime | None = None
    ) -> Sequence[FeatureSnapshot]: ...


class CandidateFeatureReaderPort(Protocol):
    def fetch_candidate_features(
        self,
        codes: Sequence[str],
        observed_at: datetime,
        *,
        include_intraday_tail: bool = False,
        include_structured_research: bool = False,
    ) -> Sequence[FeatureSnapshot]: ...

    def prepare_scoring_features(
        self,
        features: tuple[FeatureSnapshot, ...],
        observed_at: datetime,
        *,
        include_intraday_tail: bool,
    ) -> tuple[FeatureSnapshot, ...]: ...

    def read_candidate_features(
        self,
        codes: Sequence[str],
        observed_at: datetime,
        *,
        include_intraday_tail: bool = False,
        include_structured_research: bool = False,
        observe_quotes: Callable[[tuple[MarketQuote, ...]], None] | None = None,
    ) -> Sequence[FeatureSnapshot]: ...


class LongQuoteReaderPort(Protocol):
    def refresh_long_quotes(
        self,
        codes: Sequence[str],
        observed_at: datetime,
        *,
        force: bool = False,
        deadline: datetime | None = None,
        preview_context: PreviewContext | None = None,
    ) -> TargetedQuotes: ...


class ResearchReaderPort(Protocol):
    def refresh_industry_heat(self, observed_at: datetime) -> Sequence[FeatureSnapshot]: ...


class ReferenceDataPort(Protocol):
    def refresh_intraday_tail(self, codes: Sequence[str], observed_at: datetime, *, deadline: datetime | None = None) -> IntradayRefreshResult: ...


class MarketMetadataPort(Protocol):
    def health(self) -> JsonObject: ...

    def snapshot_metadata(self, codes: Sequence[str] | None = None) -> MarketSnapshotMetadata: ...
