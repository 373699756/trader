"""Read only the pinned Company release. No database, news request or scoring mutation."""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from typing import Protocol

from trader.download.domain.company_document_links import CompanyDocumentLinkSnapshot
from trader.download.domain.company_events import CompanyDataState, CompanyEventStatus
from trader.download.domain.company_facts import CompanyFacts
from trader.download.domain.company_review_hints import CompanyReviewHint
from trader.infra.serialization.canonical_codec import CanonicalDigest
from trader.recommendation.domain.selection.company_risk import ActiveRisk, ReviewHint, SelectionRisk


class _Reader(Protocol):
    @property
    def published_at(self) -> datetime | None: ...

    def visit(self, codes: Sequence[str], consume: Callable[[CompanyFacts], None]) -> None: ...

    def read_document_links(self, codes: Sequence[str]) -> CompanyDocumentLinkSnapshot: ...

    def read_review_hints(self, codes: tuple[str, ...], *, as_of: datetime) -> tuple[CompanyReviewHint, ...]: ...


@dataclass(frozen=True, slots=True)
class _Evidence:
    publication: str
    checked: frozenset[tuple[str, str]]
    confirmed: frozenset[tuple[str, str]]
    previous_session: date | None


def _events(
    facts: CompanyFacts, evidence: _Evidence, as_of: datetime, gaps: list[str],
) -> tuple[ActiveRisk, ...]:
    active: list[ActiveRisk] = []
    for row in facts.risk_events:
        if (
            row.status is not CompanyEventStatus.ONGOING or row.effective_at > as_of
            or row.last_disclosed_at > facts.published_at
            or row.resolved_at is not None and row.resolved_at <= as_of
            or row.expires_at is not None and row.expires_at <= as_of
        ):
            continue
        if (facts.code, row.event_id) not in evidence.confirmed or not all(
            (facts.code, key) in evidence.checked for key in row.evidence_ids
        ):
            if "unverified_event" not in gaps:
                gaps.append("unverified_event")
            continue
        plan = row.reduction_plan
        if plan and plan.completion_disclosed_at is not None and plan.completion_disclosed_at <= as_of:
            continue
        active.append(ActiveRisk(
            row.risk_type.value, row.risk_level, row.last_disclosed_at.date(), plan.planned_ratio_pct if plan else None,
        ))
    # Never send source text. Keep the highest severity and most recent events within a fixed input budget.
    active.sort(key=lambda event: (-event.level, -event.disclosed.toordinal(), event.kind))
    if len(active) > 3:
        gaps.append("more_events")
    return tuple(active[:3])


@dataclass(frozen=True, slots=True)
class PublishedSelectionRisk:
    reader: _Reader
    unlock_days: int
    pledge_threshold: float
    unlock_threshold: float
    open_dates: Callable[[], Sequence[date]]

    def hints(self, codes: tuple[str, ...], as_of: datetime) -> tuple[ReviewHint, ...]:
        return tuple(
            ReviewHint(item.code, item.source, item.category, item.day, item.observed_at, item.summary)
            for item in self.reader.read_review_hints(codes, as_of=as_of)
            if item.observed_at.utcoffset() is not None and item.observed_at <= as_of
        )

    def summaries(self, codes: tuple[str, ...], as_of: datetime) -> tuple[SelectionRisk, ...]:
        published = self.reader.published_at
        if published is None or published > as_of or not codes:
            return ()
        rows: list[CompanyFacts] = []
        self.reader.visit(codes, rows.append)
        links = self.reader.read_document_links(tuple(row.code for row in rows if row.risk_events))
        if not links.publication_hash:
            return ()
        try:
            calendar = self.open_dates()
        except (OSError, ValueError, RuntimeError):
            calendar = ()
        previous = max((day for day in calendar if day < as_of.date()), default=None)
        evidence = _Evidence(
            links.publication_hash,
            frozenset((item.code, item.link.evidence_id) for item in links.links
                      if item.link.body_checked and item.link.published_at <= published),
            frozenset((item.code, item.event_id) for item in links.risk_receipts if item.confirmed_at <= published),
            previous if calendar and calendar[-1] >= as_of.date() else None,
        )
        return tuple(
            self._summary(row, evidence, as_of)
            for row in rows if row.checked_at <= row.published_at <= published
        )

    def _summary(self, row: CompanyFacts, evidence: _Evidence, as_of: datetime) -> SelectionRisk:
        flags: list[str] = []
        gaps: list[str] = []
        if row.financial_state is not CompanyDataState.COMPLETE or row.latest_financial is None:
            gaps.append("financial")
        if (
            row.announcement_state is not CompanyDataState.COMPLETE or row.pending_document_count
            or row.announcement_coverage_start is None or row.announcement_coverage_end is None
            or evidence.previous_session is None or row.announcement_coverage_end < evidence.previous_session
        ):
            gaps.append("announcement")
        events = _events(row, evidence, as_of, gaps)
        if events:
            flags.extend(dict.fromkeys(event.kind for event in events))
        pledge = (
            row.pledge if row.pledge_state is CompanyDataState.COMPLETE and row.pledge is not None
            and row.pledge.day <= row.published_at.date() else None
        )
        if pledge is None:
            gaps.append("pledge")
        elif pledge.ratio_pct >= self.pledge_threshold:
            flags.append("pledge")
        end = as_of.date() + timedelta(days=self.unlock_days)
        unlock_pct, next_unlock = None, None
        if (
            row.unlock_state is CompanyDataState.COMPLETE and row.unlock_checked_at is not None
            and row.unlock_checked_at <= row.published_at and row.unlock_coverage_end is not None
            and row.unlock_coverage_end >= end
        ):
            schedule = tuple(entry for entry in row.unlock_schedule if as_of.date() <= entry.day <= end)
            unlock_pct = min(100.0, sum(entry.ratio_pct for entry in schedule))
            next_unlock = min((entry.day for entry in schedule), default=None)
            if unlock_pct >= self.unlock_threshold:
                flags.append("unlock")
        else:
            gaps.append("unlock")
        source = "company:" + CanonicalDigest((evidence.publication, row.code, row.published_at, as_of.date()))
        through = row.unlock_coverage_end if row.unlock_checked_at and row.unlock_checked_at <= row.published_at else None
        return SelectionRisk(
            row.code, source, row.published_at, tuple(flags), tuple(gaps), row.announcement_coverage_end, events,
            pledge.day if pledge else None, pledge.ratio_pct if pledge else None,
            through, unlock_pct, next_unlock,
        )


__all__ = ["PublishedSelectionRisk"]
