"""Verified, profile-specific decisions from the one intraday risk and ranking pass."""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass, replace
from datetime import datetime
from typing import Mapping

from trader.recommendation.domain.evidence.seat_review import ReviewFinding
from trader.recommendation.domain.publication.freeze_identity import FreezeItem
from trader.recommendation.domain.publication.models import Strategy
from trader.recommendation.domain.scoring.profile_identity import SCORING_PROFILE_IDS, ScoringProfileId
from trader.recommendation.domain.selection.company_risk import IssuerContext
from trader.recommendation.domain.selection.gpt_market import SelectionStock


@dataclass(frozen=True, slots=True)
class RankingCandidate:
    item: FreezeItem
    stock: SelectionStock
    earlier: ReviewFinding | None
    company: IssuerContext | None = None

    @property
    def sources(self) -> tuple[str, ...]:
        risk = self.company.risk if self.company else None
        return tuple(dict.fromkeys((
            *self.item.risk_codes, *self.stock.risk_flags, *self.stock.news_sources,
            *((risk.source,) if risk else ()),
        )))


@dataclass(frozen=True, slots=True)
class RankingGroup:
    profile: ScoringProfileId
    snapshot: str
    model: str
    candidates: tuple[RankingCandidate, ...]
    as_of: datetime


@dataclass(frozen=True, slots=True)
class RankingDecision:
    profile: ScoringProfileId
    findings: tuple[ReviewFinding, ...]
    order: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class RankingLock:
    strategy: Strategy
    at: datetime
    model: str
    evidence: str
    decision: RankingDecision
    items: tuple[FreezeItem, ...]

    def __post_init__(self) -> None:
        decision = self.decision
        codes = {entry.code for entry in decision.findings}
        if (
            self.at.utcoffset() is None or (self.at.hour, self.at.minute) != (14, 50)
            or self.strategy not in (Strategy.TOMORROW, Strategy.D25)
            or decision.profile not in SCORING_PROFILE_IDS or not self.model or len(self.evidence) != 64
            or len(decision.findings) != 10 or len(codes) != 10
            or len(decision.order) != 6 or len(set(decision.order)) != 6 or not set(decision.order) <= codes
            or tuple(item.code for item in self.items) != decision.order
            or any(count > 4 for count in Counter(item.board for item in self.items).values())
            or any(
                not item.selected or item.rank != rank or item.selection_rank != rank
                or item.target_probability is None or item.quote is None or item.quote.source_time > self.at
                for rank, item in enumerate(self.items, 1)
            )
        ):
            raise ValueError("invalid_profile_ranking")


def VerifiedOrder(
    group: RankingGroup, decision: RankingDecision, latest: Mapping[str, SelectionStock],
) -> tuple[FreezeItem, ...]:
    """Require coverage of the entire submitted pool, including all four reserves."""
    by_code = {entry.item.code: entry for entry in group.candidates}
    if (
        group.profile != decision.profile or len(group.candidates) != 10 or len(by_code) != 10
        or len(decision.findings) != 10 or {row.code for row in decision.findings} != by_code.keys()
        or len(decision.order) != 6 or len(set(decision.order)) != 6 or not set(decision.order) <= by_code.keys()
    ):
        return ()
    for row in decision.findings:
        if bool(row.source) != bool(row.summary) or row.source and row.source not in by_code[row.code].sources:
            return ()
    items = []
    for rank, code in enumerate(decision.order, 1):
        candidate = by_code[code]
        stock = latest.get(code)
        if (
            stock is None or stock.board != candidate.item.board or stock.risk_flags != candidate.stock.risk_flags
            or stock.news_sources != candidate.stock.news_sources or stock.source_time < candidate.stock.source_time
        ):
            return ()
        items.append(replace(candidate.item, selected=True, rank=rank, selection_rank=rank))
    if any(count > 4 for count in Counter(item.board for item in items).values()):
        return ()
    return tuple(items)
