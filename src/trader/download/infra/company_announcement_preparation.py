"""Read exact retained official documents before the sole normalized publication."""

import hashlib
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import datetime, timedelta

from trader.download.domain.company_announcement_normalization import (
    IsCompanyContractLink,
    NormalizeCompanyAnnouncementFacts,
    RecheckCompanyEventLink,
)
from trader.download.domain.company_descriptions import CompanyReviewDescription
from trader.download.domain.company_document_links import CompanyPublishedEvidenceLink
from trader.download.domain.company_event_extraction import (
    CompanyDocumentNeedsReview,
    CompanyDocumentRiskRelevant,
    CompanyRiskNeedsRecheck,
)
from trader.download.domain.company_events import (
    CompanyDataState,
    CompanyEventPolicy,
    CompanyEvidenceLink,
    CompanyReviewReason,
)
from trader.download.domain.company_evidence import CompanyDocument, CompanyRatio, DisclosurePartition, EvidenceMarket
from trader.download.domain.company_facts import CompanyFacts
from trader.download.domain.company_pledge import IsCompanyPledgeRevision, IsCompanyPledgeSummaryNotice
from trader.download.domain.company_reduction_scope import IsCompanyJudicialReductionNotice
from trader.download.domain.company_regulatory_warning import IsCompanyRegulatorWarningNotice
from trader.download.domain.company_unlock_notice import (
    ConfirmCompanyUnlockListing,
    IsCompanyUnlockListingNotice,
    IsCompanyUnlockListingRevision,
    IsCompanyUnlockScheduleNotice,
)
from trader.download.infra.company_announcement_links import LinkCompanyAnnouncementNumbers
from trader.download.infra.company_announcement_window import ReadCompanyAnnouncementWindow
from trader.download.infra.company_fact_inputs import (
    CompanyCoverageComplete,
    DecodeCompanyDisclosure,
    ReadCompanyRevisionWindow,
)
from trader.download.infra.company_facts_index import CompanyInputReceipt
from trader.download.infra.company_facts_protocol import EncodeCompanyTime
from trader.download.infra.company_financial_input_use import ReadUnusedCompanyFinancialInputs
from trader.download.infra.company_link_codec import DecodeCompanyLink
from trader.infra.serialization.canonical_codec import CanonicalDigest
from trader.infra.sqlite_connection import SQLiteConnection


@dataclass(frozen=True, slots=True)
class CompanyAnnouncementPreparation:
    facts: CompanyFacts
    documents: tuple[CompanyDocument, ...]
    receipts: tuple[CompanyInputReceipt, ...]
    links: tuple[CompanyPublishedEvidenceLink, ...]
    pending_retained: int


@dataclass(frozen=True, slots=True)
class CompanyAnnouncementCoverage:
    pending: int
    directory_complete: bool
    nonempty_ranges: tuple[tuple[str, str], ...]
    has_retained_material: bool
    empty_input_identity: str


def IsCompanyAnnouncementDirectoryComplete(
    collected: SQLiteConnection, window: DisclosurePartition, cutoff: datetime
) -> bool:
    """Use closed historical days and the exact current observation, never a later check."""
    day = cutoff.date().isoformat()
    instant = cutoff.isoformat()
    ranges = collected.run(
        """SELECT start_date,end_date FROM coverage
        WHERE market=? AND end_date>=? AND start_date<=? AND checked_at<=?
          AND ((end_date<? AND substr(checked_at,1,10)>end_date) OR (end_date=? AND checked_at=?))
        ORDER BY start_date,end_date""",
        (window.market, window.start.isoformat(), window.end.isoformat(), instant, day, day, instant),
    ).fetchall()
    return CompanyCoverageComplete(ranges, window.start, window.end)


def ReadCompanyAnnouncementCoverage(
    collected: SQLiteConnection, formal: SQLiteConnection, codes: tuple[str, ...], cutoff: datetime,
    extraction_hash: bytes, check: Callable[[], None],
) -> dict[str, CompanyAnnouncementCoverage]:
    """Count required missing bodies per issuer and reuse the market's exact range union in this transaction."""
    start = cutoff.date() - timedelta(days=365)
    markets = {code: EvidenceMarket(code) for code in codes}
    covered = {}
    signed = {}
    for market in sorted(set(markets.values())):
        check()
        window = DisclosurePartition(market, start, cutoff.date())
        covered[market] = IsCompanyAnnouncementDirectoryComplete(collected, window, cutoff)
        ranges = ReadCompanyRevisionWindow(collected, market, start, cutoff) if covered[market] else ()
        # A separately registered issuer original cannot turn an empty market
        # query into proof that the directory included that issuer.
        signed[market] = tuple((item.start.isoformat(), item.end.isoformat()) for item in ranges if item.received)
    pending: Counter[str] = Counter()
    retained: set[str] = set()
    unused = ReadUnusedCompanyFinancialInputs(collected, formal, codes, cutoff, extraction_hash, cancel_requested=None)
    for offset in range(0, len(codes), 128):
        check()
        batch = codes[offset:offset + 128]
        slots = ",".join("?" for _ in batch)
        # Link candidates may predate the current annual window and do not require a document task.
        retained.update(row[0] for row in collected.run(f"""SELECT DISTINCT c.code FROM disclosure_codes c
            CROSS JOIN disclosures d ON d.id=c.disclosure_id
            WHERE c.code IN ({slots}) AND d.body_checked=1 AND d.body_retained=1 AND d.published_at<=?""",
            (*batch, cutoff.isoformat())))
        for code, title, identity, source, key, record, body, checked in collected.run(f"""
            SELECT c.code,d.title,d.id,d.source,d.source_key,d.record_hash,d.body_hash,d.body_checked FROM disclosure_codes c
            CROSS JOIN disclosures d ON d.id=c.disclosure_id
            JOIN company_document_requirements required ON required.disclosure_id=d.id
            WHERE c.code IN ({slots}) AND d.kind='announcement' AND d.published_at>=? AND d.published_at<=?
            AND (d.body_checked=0 OR d.body_retained=0)""", (*batch, start.isoformat(), cutoff.isoformat())):
            if identity in unused or not CompanyDocumentNeedsReview(title) and (
                IsCompanyUnlockListingNotice(title) or IsCompanyUnlockListingRevision(title) or IsCompanyUnlockScheduleNotice(title)
                or IsCompanyPledgeSummaryNotice(title) or IsCompanyPledgeRevision(title)
            ):
                continue
            if checked and body is not None and formal.run(
                """SELECT 1 FROM company_input_receipt WHERE source=? AND source_key=? AND code=? AND record_hash=?
                AND extraction_hash=? AND body_hash=? AND outcome='valid' AND published_at<=?""",
                (source, key, code, record, extraction_hash, body, EncodeCompanyTime(cutoff)),
            ).fetchone() is not None:
                continue
            pending[code] += 1
    empty_input_identity = CanonicalDigest(((), cutoff))
    return {code: CompanyAnnouncementCoverage(pending[code], covered[market], signed[market], code in retained, empty_input_identity)
            for code, market in markets.items()}


def PrepareCompanyAnnouncements(
    collected: SQLiteConnection, formal: SQLiteConnection, previous: CompanyFacts, *, cutoff: datetime,
    extraction_hash: bytes, rule_identity: bytes, event_policy: CompanyEventPolicy,
    read_document: Callable[[bytes], str], check: Callable[[], None],
    unlock_observations: tuple[CompanyRatio, ...] = (),
    coverage: CompanyAnnouncementCoverage | None = None,
) -> CompanyAnnouncementPreparation:
    """A source receipt validates its exact body, not risk population completeness."""
    check()
    if coverage is None:
        coverage = ReadCompanyAnnouncementCoverage(collected, formal, (previous.code,), cutoff, extraction_hash, check)[previous.code]
    window, opening = ReadCompanyAnnouncementWindow(
        collected, formal, previous, cutoff, extraction_hash, coverage.nonempty_ranges, check,
    )
    if not coverage.has_retained_material:
        normalized = NormalizeCompanyAnnouncementFacts(previous, (), cutoff, event_policy, candidates=(),
            pending_count=coverage.pending, directory_complete=coverage.directory_complete,
            input_identity=coverage.empty_input_identity, window=window)
        carry = (opening,) if opening is not None and normalized.facts.announcement_state is CompanyDataState.PARTIAL else ()
        return CompanyAnnouncementPreparation(normalized.facts, (), carry, (), 0)
    start = cutoff.date() - timedelta(days=365)
    documents: list[CompanyDocument] = []
    unlock_documents: list[CompanyDocument] = []
    reviews: list[CompanyReviewReason] = []
    identities: list[tuple[str, str, str, bytes, str]] = []
    reproofs: list[CompanyInputReceipt] = []
    pending_retained = 0
    unlock_pending = 0
    rule_id = rule_identity.hex()
    risk_policy = "announcement_risk:" + rule_id
    risk_rule_hash = hashlib.sha256(risk_policy.encode()).digest()
    unlock_end = cutoff.date() + timedelta(days=event_policy.unlock_days)
    unlock_observations = tuple(item for item in unlock_observations if item.code == previous.code
        and item.ratio_pct > 0 and cutoff.date() <= item.day <= unlock_end
    ) if previous.unlock_state is not CompanyDataState.COMPLETE else ()
    revision = _latest_unlock_revision(collected, previous.code, start.isoformat(), cutoff.isoformat()) if unlock_observations else None
    unlock_policy = CanonicalDigest((rule_id, unlock_observations, revision)) if unlock_observations else None
    rows = collected.run("""SELECT d.*,c.code,x.payload_hash FROM disclosure_codes c
        CROSS JOIN disclosures d ON d.id=c.disclosure_id
        JOIN company_document_requirements required ON required.disclosure_id=d.id
        JOIN document_extractions x ON x.disclosure_id=d.id AND x.record_hash=d.record_hash
        WHERE c.code=? AND d.source='cninfo' AND d.kind='announcement'
        AND d.body_checked=1 AND d.body_retained=1 AND d.published_at>=? AND d.published_at<=?
        AND (SELECT COUNT(*) FROM disclosure_codes members WHERE members.disclosure_id=d.id)=1
        ORDER BY d.published_at,d.source_key""", (previous.code, start.isoformat(), cutoff.isoformat()))
    for row in rows:
        check()
        title = row["title"]
        supplemental = not CompanyDocumentNeedsReview(title)
        if supplemental and (
            IsCompanyPledgeSummaryNotice(title) or IsCompanyPledgeRevision(title) or IsCompanyUnlockScheduleNotice(title)
        ):
            continue
        is_unlock = supplemental and IsCompanyUnlockListingNotice(title)
        if is_unlock and (unlock_policy is None or revision is not None and row["published_at"] <= revision):
            continue
        if supplemental and IsCompanyUnlockListingRevision(title):
            continue
        proof_policy = unlock_policy if is_unlock and unlock_policy is not None else rule_id
        selected = unlock_documents if is_unlock else documents
        body_hash, payload_hash = row["body_hash"], row["payload_hash"]
        if not isinstance(body_hash, bytes) or len(body_hash) != 32 or not isinstance(payload_hash, bytes) or len(payload_hash) != 32:
            raise ValueError("company_announcement_material_identity_invalid")
        item = DecodeCompanyDisclosure(row)
        receipt = formal.run("""SELECT outcome,body_hash,policy_id FROM company_input_receipt
            WHERE code=? AND source=? AND source_key=? AND record_hash=? AND extraction_hash=?
            AND published_at<=?""", (previous.code, item.source, item.identity, item.digest, extraction_hash, EncodeCompanyTime(cutoff))).fetchone()
        reproof = None
        if receipt is not None and receipt[1] == body_hash:
            if receipt[0] == "valid":
                if receipt[2] == proof_policy or not (
                    IsCompanyJudicialReductionNotice(title) or IsCompanyRegulatorWarningNotice(title)
                    or CompanyRiskNeedsRecheck(title)
                ):
                    continue
                # Preserve the original valid receipt and its time. Re-evaluate this exact retained
                # input once under the current local rules and commit the attempt with its outcome.
                if formal.run("""SELECT 1 FROM company_input_receipt WHERE source=? AND source_key=? AND code=?
                    AND record_hash=? AND extraction_hash=? AND body_hash=? AND policy_id=? AND outcome='field_attempted'""",
                    (item.source, item.identity, previous.code, item.digest, risk_rule_hash, body_hash, risk_policy)).fetchone() is not None:
                    continue
                reproof = CompanyInputReceipt(item.source, item.identity, previous.code, item.digest, risk_rule_hash,
                    body_hash, cutoff, "field_attempted", risk_policy)
            elif receipt[0] == "directory_observed" and receipt[2] == proof_policy:
                continue
        if formal.run("""SELECT 1 FROM company_input_receipt WHERE code=? AND source=? AND source_key=?
            AND outcome='valid' AND (record_hash<>? OR body_hash<>?) LIMIT 1""",
            (previous.code, item.source, item.identity, item.digest, body_hash)).fetchone() is not None:
            scopes = tuple(scope for scope, events in (("risk", previous.risk_events), ("positive", previous.positive_events))
                if any(item.identity in event.evidence_ids for event in events))
            if not scopes:
                scopes = ("unlock" if is_unlock else "risk" if CompanyDocumentRiskRelevant(item.title) else "positive",)
            reviews.extend(CompanyReviewReason(scope, "revision_pending", item.identity, cutoff,
                "同来源公告内容变化，正式修订关系尚未核实") for scope in scopes)
            identities.append((item.source, item.identity, item.digest, body_hash, proof_policy))
            continue
        if len(selected) >= (2 if is_unlock else 8):
            if is_unlock:
                unlock_pending += 1
            else:
                pending_retained += 1
            continue
        text = read_document(body_hash)
        check()
        if hashlib.sha256(text.encode()).digest() != body_hash:
            raise ValueError("company_announcement_body_hash_mismatch")
        selected.append(CompanyDocument(item, text, True))
        identities.append((item.source, item.identity, item.digest, body_hash, proof_policy))
        if reproof is not None:
            reproofs.append(reproof)
    candidates = []
    verified_candidate_ids = []
    pending_links = {review.evidence_id for review in previous.review_reasons
                     if review.reason_code in {"resolution_unlinked", "progress_unlinked", "cancellation_unlinked"}}
    pending_links.difference_update(document.disclosure.identity for document in documents)
    for row in collected.run("""SELECT link.payload,d.source,d.source_key,d.record_hash,d.body_hash,d.published_at,d.title,
        c.code,d.url,d.kind FROM document_link_candidates link
        JOIN disclosures d ON d.source=link.source AND d.source_key=link.source_key AND d.record_hash=link.record_hash
        JOIN disclosure_codes c ON c.disclosure_id=d.id
        WHERE c.code=? AND link.extraction_hash=? AND d.body_checked=1 AND d.body_retained=1 AND d.published_at<=?
        ORDER BY d.published_at,d.source_key""", (previous.code, extraction_hash, cutoff.isoformat())):
        check()
        candidate = DecodeCompanyLink(row[0])
        if candidate.evidence_id != row[2] or candidate.published_at.isoformat() != row[5]:
            raise ValueError("company_announcement_link_identity_invalid")
        if candidate.evidence_id in pending_links and (
            candidate.closures and CompanyRiskNeedsRecheck(row[6]) or IsCompanyContractLink(candidate)
        ):
            text = read_document(row[4])
            if hashlib.sha256(text.encode()).digest() != row[4]:
                raise ValueError("company_announcement_body_hash_mismatch")
            retained = CompanyDocument(DecodeCompanyDisclosure(row), text, True)
            candidate = RecheckCompanyEventLink(candidate, retained, cutoff, event_policy)
        candidates.append(candidate)
        receipt = formal.run("""SELECT policy_id FROM company_input_receipt WHERE code=? AND source=? AND source_key=?
            AND record_hash=? AND body_hash=? AND extraction_hash=? AND outcome='valid' AND published_at<=?""",
            (previous.code, row[1], row[2], row[3], row[4], extraction_hash, EncodeCompanyTime(cutoff))).fetchone()
        if receipt is None:
            continue
        if receipt[0] != rule_id and CompanyRiskNeedsRecheck(row[6]) and formal.run(
            """SELECT 1 FROM company_input_receipt WHERE code=? AND source=? AND source_key=?
            AND record_hash=? AND body_hash=? AND extraction_hash=? AND policy_id=?
            AND outcome='field_attempted' AND published_at<=?""",
            (previous.code, row[1], row[2], row[3], row[4], risk_rule_hash, risk_policy, EncodeCompanyTime(cutoff)),
        ).fetchone() is None:
            continue
        verified_candidate_ids.append(candidate.evidence_id)
    linked_candidates = LinkCompanyAnnouncementNumbers(collected, previous.code, tuple(candidates))
    normalized = NormalizeCompanyAnnouncementFacts(previous, tuple(documents), cutoff, event_policy,
        candidates=linked_candidates, pending_count=coverage.pending + pending_retained, directory_complete=coverage.directory_complete,
        input_identity=CanonicalDigest((tuple((source, key, record, body.hex()) for source, key, record, body, policy in identities if policy == rule_id), cutoff)),
        revision_reviews=tuple(reviews), verified_candidate_ids=tuple(verified_candidate_ids), window=window)
    facts, unlock_ids = _prepare_unlock_events(normalized.facts, unlock_documents, unlock_observations, cutoff)
    verified_ids = frozenset((*normalized.verified_evidence_ids, *unlock_ids))
    rechecked_ids = {receipt.source_key for receipt in reproofs}
    receipts = tuple(CompanyInputReceipt(source, key, previous.code, record, extraction_hash, body, cutoff,
        "valid" if key in verified_ids else "directory_observed", policy)
        for source, key, record, body, policy in identities
        if key not in rechecked_ids) + tuple(reproofs)
    if opening is not None and facts.announcement_state is CompanyDataState.PARTIAL:
        receipts = (*receipts, opening)
    referenced = {key for event in facts.risk_events + facts.positive_events for key in event.evidence_ids}
    referenced.update(review.evidence_id for review in facts.review_reasons if review.evidence_id is not None)
    links = tuple(CompanyPublishedEvidenceLink(previous.code, document.disclosure.source, document.disclosure.digest,
        CompanyEvidenceLink(document.disclosure.identity, document.disclosure.title, document.disclosure.url,
            document.disclosure.published_at, document.disclosure.identity in verified_ids))
        for document in (*documents, *unlock_documents) if document.disclosure.identity in referenced)
    verified_documents = tuple(document for document in documents if document.disclosure.identity in verified_ids)
    return CompanyAnnouncementPreparation(facts, verified_documents, receipts, links, pending_retained + unlock_pending)


def _latest_unlock_revision(collected: SQLiteConnection, code: str, start: str, cutoff: str) -> str | None:
    rows = collected.run("""SELECT d.title,d.published_at FROM disclosure_codes c
        CROSS JOIN disclosures d ON d.id=c.disclosure_id
        JOIN company_document_requirements required ON required.disclosure_id=d.id
        WHERE c.code=? AND d.source='cninfo' AND d.kind='announcement' AND d.published_at>=? AND d.published_at<=?
        ORDER BY d.published_at DESC""", (code, start, cutoff))
    return next((row[1] for row in rows if IsCompanyUnlockListingRevision(row[0])), None)


def _prepare_unlock_events(
    facts: CompanyFacts, documents: list[CompanyDocument], observations: tuple[CompanyRatio, ...], cutoff: datetime,
) -> tuple[CompanyFacts, tuple[str, ...]]:
    confirmed = tuple((document.disclosure.identity, event) for document in documents
        if (event := ConfirmCompanyUnlockListing(document, observations, cutoff)) is not None)
    existing_days = {item.day for item in facts.unlock_schedule}
    accepted = tuple((evidence, event) for evidence, event in confirmed
        if event.day not in existing_days and sum(other.day == event.day for _, other in confirmed) == 1)
    if not accepted:
        return facts, ()
    reviews = tuple(CompanyReviewReason("unlock", "window_incomplete", evidence, cutoff, CompanyReviewDescription("window_incomplete"))
        for evidence, _ in accepted)
    return replace(facts, unlock_schedule=tuple(sorted((*facts.unlock_schedule, *(event for _, event in accepted)), key=lambda item: item.day)),
        unlock_state=CompanyDataState.PARTIAL,
        review_reasons=tuple(sorted((*facts.review_reasons, *reviews), key=lambda item: (item.scope, item.evidence_id or "", item.reason_code))),
        published_at=cutoff), tuple(evidence for evidence, _ in accepted)


__all__ = [
    "CompanyAnnouncementCoverage",
    "CompanyAnnouncementPreparation",
    "IsCompanyAnnouncementDirectoryComplete",
    "PrepareCompanyAnnouncements",
    "ReadCompanyAnnouncementCoverage",
]
