"""Compile issuer documents and extend only a previously verified risk window."""

from dataclasses import dataclass, replace
from datetime import datetime, timedelta

from trader.download.domain.company_announcement_numbers import ExtractCompanyAnnouncementNumbers
from trader.download.domain.company_event_extraction import (
    CompanyDocumentRiskRelevant,
    CompanyLinkCandidate,
    ExtractCompanyEvents,
    ExtractCompanyLinkCandidate,
    ResolveCompanyLinks,
)
from trader.download.domain.company_events import (
    CompanyDataState,
    CompanyEventPolicy,
    CompanyPositiveType,
    CompanyReviewReason,
)
from trader.download.domain.company_evidence import CompanyDocument, CompanyEvidenceInput
from trader.download.domain.company_facts import (
    CompanyFacts,
    CompileCompanyFacts,
    FinalizeCompanyFacts,
    NormalizeCompanyReviewReasons,
)
from trader.download.domain.company_risk_closure import IsCompanyInvestigationRevision


@dataclass(frozen=True, slots=True)
class CompanyAnnouncementNormalization:
    facts: CompanyFacts
    verified_evidence_ids: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class CompanyAnnouncementWindow:
    """Evidence checked against a continuous, formally published opening position."""

    annual_documents: frozenset[str]
    required_risks: frozenset[str]
    verified: frozenset[str]
    failure: str | None


def IsCompanyRiskRevision(title: str, text: str = "") -> bool:
    """Distinguish revocation of an investigation from revocation of its closure."""
    compact = "".join(title.split()).replace("撤回终止上市", "终止上市")
    if not CompanyDocumentRiskRelevant(compact):
        return False
    if any(marker in compact for marker in ("更正", "修订", "修正", "撤回", "撤销公告", "作废", "取消披露", "勘误", "补正")):
        return True
    return IsCompanyInvestigationRevision(compact, "".join(text.split()))


def IsCompanyContractLink(candidate: CompanyLinkCandidate) -> bool:
    return candidate.positive is not None and candidate.positive.event_type is CompanyPositiveType.OPERATING_CONTRACT


def RecheckCompanyEventLink(
    candidate: CompanyLinkCandidate, document: CompanyDocument, cutoff: datetime, policy: CompanyEventPolicy,
) -> CompanyLinkCandidate:
    """Keep validated references. Derive risk closure and contract effect from the retained text."""
    current = ExtractCompanyLinkCandidate(document, cutoff, policy)
    if (current is None or current.evidence_id != candidate.evidence_id or current.subject is not candidate.subject
        or current.published_at != candidate.published_at or current.cases != candidate.cases):
        return replace(candidate, closures=(), positive=None)
    return replace(candidate, closures=current.closures, positive=current.positive, cancellation=current.cancellation)


def NormalizeCompanyAnnouncementFacts(
    previous: CompanyFacts, documents: tuple[CompanyDocument, ...], cutoff: datetime, policy: CompanyEventPolicy,
    *, candidates: tuple[CompanyLinkCandidate, ...], pending_count: int, directory_complete: bool,
    input_identity: str, revision_reviews: tuple[CompanyReviewReason, ...] = (),
    verified_candidate_ids: tuple[str, ...] = (),
    window: CompanyAnnouncementWindow | None = None,
) -> CompanyAnnouncementNormalization:
    """Use the event/link owners; preserve financial, ratio and independent risk facts."""
    if cutoff.utcoffset() is None or cutoff < previous.published_at or pending_count < 0:
        raise ValueError("company_announcement_normalization_scope_invalid")
    unresolved = any(review.evidence_id in verified_candidate_ids and review.reason_code in {
        "progress_unlinked", "resolution_unlinked", "cancellation_unlinked",
    } for review in previous.review_reasons)
    window_start = cutoff.date() - timedelta(days=365)
    window_newly_covered = directory_complete and (
        previous.announcement_coverage_start is None or previous.announcement_coverage_start > window_start
        or previous.announcement_coverage_end is None or previous.announcement_coverage_end < cutoff.date()
    )
    if (window is None and previous.announcement_state is not CompanyDataState.COMPLETE
        and not documents and not revision_reviews and not unresolved and not window_newly_covered
        and pending_count == previous.pending_document_count):
        return CompanyAnnouncementNormalization(previous, ())
    eligible: list[CompanyDocument] = []
    reviews = list(revision_reviews)
    verified_ids = []
    for document in documents:
        item = document.disclosure
        if item.codes != (previous.code,) or item.published_at > cutoff or item.kind != "announcement":
            raise ValueError("company_announcement_document_scope_invalid")
        if IsCompanyRiskRevision(item.title, document.text):
            reviews.append(CompanyReviewReason("risk", "revision_pending", item.identity, cutoff, "风险公告修订关系待核实"))
            continue
        if ExtractCompanyAnnouncementNumbers(document.text).issuer_codes != (previous.code,):
            reviews.append(CompanyReviewReason("risk" if CompanyDocumentRiskRelevant(item.title) else "positive",
                "subject_unverified", item.identity, cutoff, "公告原文证券身份未核实"))
            continue
        eligible.append(document)
        if ExtractCompanyEvents((document,), cutoff, policy).checked_documents == 1:
            verified_ids.append(item.identity)
    failure = "initial_risk_state_unverified"
    if window is not None:
        verified = window.verified.union(verified_ids)
        failure = window.failure or ""
        if not directory_complete:
            failure = "window_incomplete"
        elif not failure and (
            pending_count or not window.annual_documents.intersection(verified)
            or not window.required_risks.issubset(verified)
        ):
            failure = "coverage_mismatch"
    snapshot = CompanyEvidenceInput(previous.code, cutoff, window_start, cutoff.date(),
        input_identity, tuple(eligible), not failure, (), None, (), False, (), False,
        (f"announcements:{failure}",) if failure else ())
    reviewed_previous = replace(previous, review_reasons=(*previous.review_reasons, *revision_reviews))
    compiled = CompileCompanyFacts(snapshot, policy, previous=reviewed_previous)
    # The general compiler removes expired risks from its active projection.
    # Keep the extractor's actual resolution and its evidence in this journal.
    extracted = ExtractCompanyEvents(tuple(eligible), cutoff, policy, previous_risks=previous.risk_events)
    retained_risks = extracted.risks + tuple(event for event in previous.risk_events
        if event.event_id not in {current.event_id for current in extracted.risks})
    disputed = {item.evidence_id for item in (*previous.review_reasons, *reviews)
        if item.scope == "risk" and item.reason_code == "revision_pending"}
    originals = {document.disclosure.identity: document for document in eligible}
    linked = ResolveCompanyLinks(tuple(
        RecheckCompanyEventLink(candidate, originals[candidate.evidence_id], cutoff, policy)
        if (candidate.closures or IsCompanyContractLink(candidate)) and candidate.evidence_id in originals else candidate
        for candidate in candidates
        if candidate.evidence_id not in disputed and candidate.evidence_id in (*verified_ids, *verified_candidate_ids)),
        retained_risks, compiled.positive_events, compiled.review_reasons, policy)
    compiled = FinalizeCompanyFacts(compiled, snapshot, linked, previous)
    old_reviews = tuple(item for item in previous.review_reasons if item.scope not in {"risk", "positive"})
    combined = tuple(item for item in compiled.review_reasons if item.scope in {"risk", "positive"}) + tuple(reviews)
    complete = compiled.announcement_state is CompanyDataState.COMPLETE and not any(item.scope == "risk" for item in combined)
    result = replace(previous, risk_events=linked.risks, positive_events=compiled.positive_events,
        review_reasons=NormalizeCompanyReviewReasons((*old_reviews, *combined), previous.review_reasons),
        pending_document_count=pending_count, announcement_state=CompanyDataState.COMPLETE if complete else CompanyDataState.PARTIAL,
        announcement_coverage_start=snapshot.window_start if directory_complete else previous.announcement_coverage_start,
        announcement_coverage_end=snapshot.window_end if directory_complete else previous.announcement_coverage_end,
        checked_at=cutoff if complete or verified_ids else previous.checked_at, published_at=cutoff)
    if replace(result, published_at=previous.published_at) == previous:
        result = previous
    return CompanyAnnouncementNormalization(result, tuple(verified_ids))


__all__ = [
    "CompanyAnnouncementNormalization",
    "CompanyAnnouncementWindow",
    "IsCompanyRiskRevision",
    "NormalizeCompanyAnnouncementFacts",
    "IsCompanyContractLink",
    "RecheckCompanyEventLink",
]
