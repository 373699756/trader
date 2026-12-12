"""Supplier-facing protocols for recommendation market-data orchestration.

Concrete vendor clients are composed in ``bootstrap``.  Recommendation
orchestrators depend on these narrow protocols so vendor classes and SDK
details do not cross the market-data boundary.
"""

from __future__ import annotations

import threading
from collections.abc import Callable, Sequence
from datetime import date, datetime
from typing import Protocol

from trader.infra.market_data.observations import SourceObservation
from trader.infra.market_data.source_health import (
    ModelIndustrySourceHealth,
    ReferenceSourceHealth,
    SecurityMasterSourceHealth,
)
from trader.recommendation.domain.market.models import MarketQuote
from trader.recommendation.domain.market.tail import MinuteBar
from trader.recommendation.domain.publication.preview import PreviewContext


class FullMarketSourcePort(Protocol):
    def fetch_market(self) -> Sequence[MarketQuote]: ...


class CandidateQuoteSourcePort(Protocol):
    def fetch_quotes(
        self,
        codes: Sequence[str],
        *,
        timeout_seconds: float | None = None,
        cancel_event: threading.Event | None = None,
    ) -> Sequence[MarketQuote]: ...


class IntradaySourcePort(Protocol):
    def fetch_intraday_minutes(
        self,
        code: str,
        *,
        now: datetime | None = None,
        deadline: float | None = None,
        cancelled: Callable[[], bool] | None = None,
        preview_context: PreviewContext | None = None,
    ) -> tuple[MinuteBar, ...]: ...


FullMarketFetcher = Callable[[datetime | None, threading.Event], Sequence[MarketQuote]]


class IndustryReferenceSourcePort(Protocol):
    def fetch(self, observed_at: datetime) -> Sequence[SourceObservation]: ...


class SecurityMasterSourcePort(Protocol):
    def fetch(self, observed_at: datetime) -> Sequence[SourceObservation]: ...

    def health(self) -> SecurityMasterSourceHealth: ...


class ModelIndustrySourcePort(IndustryReferenceSourcePort, Protocol):
    def health(self) -> ModelIndustrySourceHealth: ...


class ReferenceSourcePort(Protocol):
    def supports(self, dataset: str) -> bool: ...

    def fetch_security_master(self, observed_at: datetime) -> Sequence[SourceObservation]: ...

    def fetch_trading_calendar(
        self,
        start_date: date,
        end_date: date,
        observed_at: datetime,
    ) -> Sequence[SourceObservation]: ...

    def health(self) -> ReferenceSourceHealth: ...


__all__ = [
    "CandidateQuoteSourcePort",
    "FullMarketFetcher",
    "FullMarketSourcePort",
    "IndustryReferenceSourcePort",
    "IntradaySourcePort",
    "ModelIndustrySourcePort",
    "ReferenceSourcePort",
    "SecurityMasterSourcePort",
]
