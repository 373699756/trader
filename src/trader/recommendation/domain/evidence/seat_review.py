"""Advisory risk checks for the selected seats of a single intraday capture."""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime
from typing import Literal

from trader.recommendation.domain.evidence.hotspots import HotspotView
from trader.recommendation.domain.publication.freeze_identity import ScoredFreeze
from trader.recommendation.domain.publication.models import Strategy
from trader.recommendation.domain.scoring.profile_identity import SCORING_PROFILE_IDS, ScoringProfileId
from trader.recommendation.domain.selection.company_risk import IssuerContext, ReviewHint

CurrentBoards = tuple[tuple[ScoringProfileId, ScoredFreeze], ...]


@dataclass(frozen=True, slots=True)
class ReviewSeat:
    profile: ScoringProfileId
    strategy: Strategy
    snapshot: str
    rank: int
    code: str


@dataclass(frozen=True, slots=True)
class ReviewNews:
    topic: str
    source_url: str


@dataclass(frozen=True, slots=True)
class ReviewSubject:
    code: str
    risks: tuple[str, ...]
    news: tuple[ReviewNews, ...]
    company: IssuerContext | None = None
    hints: tuple[ReviewHint, ...] = ()

    @property
    def sources(self) -> tuple[str, ...]:
        risk = self.company.risk if self.company else None
        return (
            *self.risks, *(entry.source_url for entry in self.news),
            *((risk.source,) if risk else ()), *(item.source for item in self.hints),
        )


@dataclass(frozen=True, slots=True)
class ReviewCapture:
    seats: tuple[ReviewSeat, ...]
    subjects: tuple[ReviewSubject, ...]


@dataclass(frozen=True, slots=True)
class ReviewFinding:
    code: str
    source: str
    summary: str


@dataclass(frozen=True, slots=True)
class SeatReview:
    seat: ReviewSeat
    observed_at: datetime
    status: Literal["pending_verification", "no_finding", "unavailable"]
    source: str = ""
    summary: str = ""
    failure: str = ""
    single_source: bool = False
    review_only: bool = False


def CaptureReviewSeats(boards: CurrentBoards, news: HotspotView, as_of: datetime) -> ReviewCapture:
    """Use only visible local selections. No event, score or action is created by a reply."""
    if as_of.utcoffset() is None:
        raise ValueError("review_time_invalid")
    seen: set[tuple[ScoringProfileId, Strategy]] = set()
    seats: list[ReviewSeat] = []
    risks: dict[str, set[str]] = defaultdict(set)
    events: dict[str, set[ReviewNews]] = defaultdict(set)
    for profile, board in boards:
        if (
            profile not in SCORING_PROFILE_IDS or (profile, board.strategy) in seen
            or board.strategy not in (Strategy.TOMORROW, Strategy.D25)
            or board.is_formal or board.preview_context is not None
            or board.trade_date != as_of.date() or board.observed_at > as_of
        ):
            raise ValueError("review_board_invalid")
        seen.add((profile, board.strategy))
        chosen = tuple(item for item in board.items if item.selected)
        if len(chosen) > 6 or len({item.code for item in chosen}) != len(chosen):
            raise ValueError("review_seats_invalid")
        for item in chosen:
            seats.append(ReviewSeat(profile, board.strategy, board.version, item.rank, item.code))
            risks[item.code].update(item.risk_codes)
    snapshot = news.snapshot
    if (
        news.status == "current" and snapshot is not None and snapshot.updated_at <= as_of
        and snapshot.updated_at.astimezone(as_of.tzinfo).date() == as_of.date()
    ):
        for theme in snapshot.themes:
            for stock in theme.stocks:
                if stock.code in risks:
                    events[stock.code].add(ReviewNews(theme.name, stock.source_url))
    return ReviewCapture(tuple(seats), tuple(
        ReviewSubject(code, tuple(sorted(facts)), tuple(sorted(events[code], key=lambda item: (item.source_url, item.topic))))
        for code, facts in sorted(risks.items())
    ))
