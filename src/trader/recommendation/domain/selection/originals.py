"""Immutable intraday GPT originals. Live observations never change these values."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime

from trader.infra.serialization.canonical_codec import CanonicalDigest
from trader.recommendation.domain.market.models import Board
from trader.recommendation.domain.publication.models import Strategy


@dataclass(frozen=True, slots=True)
class OriginalSeat:
    rank: int
    code: str
    name: str
    board: Board
    reason: str
    risk: str
    source: str
    price: float
    source_time: datetime
    received_time: datetime
    quote_source: str
    evidence_digest: str
    unverified_st: bool


@dataclass(frozen=True, slots=True)
class SelectionOriginal:
    strategy: Strategy
    published_at: datetime
    scan_model: str
    final_model: str
    news_status: str
    total: int
    eligible: int
    covered: int
    batch_count: int
    market_digest: str
    final_input_digest: str
    scan_digest: str
    final_digest: str
    seats: tuple[OriginalSeat, ...]

    @property
    def digest(self) -> str:
        return CanonicalDigest(self)


@dataclass(frozen=True, slots=True)
class SelectionView:
    trade_date: date
    originals: tuple[SelectionOriginal, ...] = ()
    errors: tuple[tuple[Strategy, str], ...] = ()
