"""Check the opening publication and material behind an issuer's annual risk window."""

from __future__ import annotations

from collections.abc import Callable
from datetime import date, datetime, timedelta

from trader.download.domain.company_announcement_normalization import CompanyAnnouncementWindow, IsCompanyRiskRevision
from trader.download.domain.company_event_extraction import CompanyDocumentNeedsReview, CompanyDocumentRiskRelevant
from trader.download.domain.company_events import CompanyDataState
from trader.download.domain.company_facts import CompanyFacts
from trader.download.infra.company_facts_index import CompanyInputReceipt
from trader.download.infra.company_facts_protocol import (
    DATA_STATES,
    EncodeCompanyDate,
    EncodeCompanyTime,
    RequireCompanyTime,
)
from trader.infra.serialization.canonical_codec import CanonicalDigest
from trader.infra.sqlite_connection import SQLiteConnection

_OPENING = "verified_announcement_window"


def _opening(
    formal: SQLiteConnection, previous: CompanyFacts, cutoff: datetime, extraction_hash: bytes
) -> tuple[bool, CompanyInputReceipt | None]:
    """A suspended check may reuse its original formal head, never a PARTIAL row by itself."""
    start = cutoff.date() - timedelta(days=365)
    code = previous.code
    key = f"annual_risk:{code}"
    end = previous.announcement_coverage_end
    if end is None or end < start or end > cutoff.date():
        return False, None
    if previous.announcement_state is CompanyDataState.COMPLETE:
        if (
            previous.announcement_coverage_start is None
            or previous.announcement_coverage_start > end - timedelta(days=365)
            or end > previous.checked_at.date() or previous.checked_at > previous.published_at
            or previous.pending_document_count
            or any(review.scope == "risk" for review in previous.review_reasons)
        ):
            return False, None
        # The common publication can carry a later adoption time for other
        # facts. Visibility of this issuer's source inputs uses its own cutoff.
        head = formal.run(
            """SELECT m.scope,m.content_hash FROM company_publication p
            JOIN company_normalization_commit m ON m.content_hash=p.content_hash
                AND m.extraction_hash=p.extraction_hash AND m.published_at=p.published_at
            JOIN company_facts f ON f.code=?
            WHERE p.singleton=1 AND p.extraction_hash=? AND f.published_at<=?
              AND f.announcement_state=? AND f.announcement_start_date=? AND f.announcement_end_date=?
              AND f.pending_docs=0 AND f.checked_at<=f.published_at AND f.published_at<=m.published_at
            ORDER BY m.scope LIMIT 1""",
            (
                code, extraction_hash, EncodeCompanyTime(cutoff), DATA_STATES[CompanyDataState.COMPLETE],
                EncodeCompanyDate(previous.announcement_coverage_start), EncodeCompanyDate(end),
            ),
        ).fetchone()
        if head is None:
            return False, None
        return True, CompanyInputReceipt(
            "company_publication",
            key,
            code,
            CanonicalDigest((code, end, head[0], head[1].hex())),
            extraction_hash,
            None,
            cutoff,
            "valid",
            f"{_OPENING}:{end}:{head[0]}",
        )
    if previous.announcement_state is not CompanyDataState.PARTIAL:
        return False, None
    for policy, digest, scope, content_hash, stamp in formal.run(
        """SELECT r.policy_id,r.record_hash,m.scope,m.content_hash,m.published_at
        FROM company_input_receipt r JOIN company_normalization_commit m ON m.scope=substr(r.policy_id,-64)
        WHERE r.source='company_publication' AND r.source_key=? AND r.code=? AND r.extraction_hash=?
          AND r.outcome='valid' AND r.policy_id GLOB ? AND r.body_hash IS NULL
          AND m.extraction_hash=r.extraction_hash AND r.published_at<=?""",
        (key, code, extraction_hash, _OPENING + ":*", EncodeCompanyTime(cutoff)),
    ):
        try:
            day = date.fromisoformat(policy.split(":")[1])
        except ValueError:
            continue
        if (
            start <= day <= min(end, RequireCompanyTime(stamp).date())
            and policy == f"{_OPENING}:{day}:{scope}"
            and digest == CanonicalDigest((code, day, scope, content_hash.hex()))
        ):
            return True, None
    return False, None


def ReadCompanyAnnouncementWindow(
    collected: SQLiteConnection,
    formal: SQLiteConnection,
    previous: CompanyFacts,
    cutoff: datetime,
    extraction_hash: bytes,
    nonempty_ranges: tuple[tuple[str, str], ...],
    check: Callable[[], None],
) -> tuple[CompanyAnnouncementWindow | None, CompanyInputReceipt | None]:
    """Keep withdrawals, changed issuers, unsupported revisions and missing originals visible."""
    trusted, receipt = _opening(formal, previous, cutoff, extraction_hash)
    if not trusted:
        return None, None
    start = cutoff.date() - timedelta(days=365)
    annual: set[str] = set()
    required = {key for risk in previous.risk_events for key in risk.evidence_ids}
    verified: set[str] = set()
    failure = None
    # Pre-window cases can survive raw-material release. The formal link and its
    # original valid receipt are still required, including verified resolutions.
    for key in required:
        check()
        link = formal.run(
            """SELECT d.published_at FROM company_document_link d
            JOIN company_input_receipt r ON r.source=d.source AND r.source_key=d.evidence_id
                AND r.code=d.code AND r.record_hash=d.record_hash AND r.extraction_hash=?
            WHERE d.code=? AND d.evidence_id=? AND d.body_checked=1 AND r.outcome='valid'
                AND length(r.body_hash)=32 AND d.published_at<=r.published_at AND r.published_at<=?""",
            (extraction_hash, previous.code, key, EncodeCompanyTime(cutoff)),
        ).fetchone()
        if link is None:
            failure = "coverage_mismatch"
        elif RequireCompanyTime(link[0]).date() < start:
            verified.add(key)
    rows = collected.run(
        """SELECT d.source,d.source_key,d.title,d.published_at,d.record_hash,d.body_hash,d.body_checked,x.extracted_at,
                EXISTS(SELECT 1 FROM document_supersessions s WHERE s.disclosure_id=d.id OR s.replacement_id=d.id),
                (SELECT COUNT(*) FROM disclosure_codes members WHERE members.disclosure_id=d.id)
        FROM disclosure_codes c CROSS JOIN disclosures d ON d.id=c.disclosure_id
        LEFT JOIN document_extractions x ON x.disclosure_id=d.id AND x.record_hash=d.record_hash
        WHERE c.code=? AND d.kind='announcement' AND d.published_at BETWEEN ? AND ?""",
        (previous.code, start.isoformat(), cutoff.isoformat()),
    )
    for source, key, title, published, record, body, checked, extracted, superseded, members in rows:
        check()
        if key not in required and not CompanyDocumentNeedsReview(title):
            continue
        if key in required or CompanyDocumentRiskRelevant(title):
            required.add(key)
            if superseded or IsCompanyRiskRevision(title):
                failure = "revision_pending"
        if (
            source != "cninfo" or members != 1 or not checked or not isinstance(body, bytes) or len(body) != 32
            or not extracted or not published <= extracted <= cutoff.isoformat() or superseded
            or not any(left <= published[:10] <= right for left, right in nonempty_ranges)
        ):
            if key in required and not failure:
                failure = "coverage_mismatch"
            continue
        annual.add(key)
        proof = formal.run(
            """SELECT record_hash,body_hash,published_at FROM company_input_receipt
            WHERE source=? AND source_key=? AND code=? AND extraction_hash=? AND outcome='valid'""",
            (source, key, previous.code, extraction_hash),
        )
        for signed_record, signed_body, signed_at in proof:
            if (
                signed_record == record and signed_body == body
                and datetime.fromisoformat(published) <= RequireCompanyTime(signed_at) <= cutoff
            ):
                verified.add(key)
            elif key in required:
                failure = "revision_pending"
    if not failure and required.difference(annual, verified):
        failure = "revision_pending"
    return CompanyAnnouncementWindow(frozenset(annual), frozenset(required), frozenset(verified), failure), receipt


__all__ = ["ReadCompanyAnnouncementWindow"]
