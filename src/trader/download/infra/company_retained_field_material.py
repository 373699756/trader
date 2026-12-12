"""Locate retained original evidence for explicit local company field recovery."""

from collections.abc import Callable, Iterator
from datetime import datetime

from trader.download.domain.company_evidence import Disclosure
from trader.download.infra.company_fact_inputs import DecodeCompanyDisclosure
from trader.download.infra.company_facts_protocol import EVIDENCE_SOURCES, EncodeCompanyTime
from trader.infra.sqlite_connection import SQLiteConnection


def ReadRetainedCompanyFieldMaterial(
    retained: SQLiteConnection,
    formal: SQLiteConnection,
    codes: frozenset[str],
    cutoff: datetime,
    extraction_hash: bytes,
    check: Callable[[], None],
) -> Iterator[tuple[Disclosure, bytes]]:
    """Locate a previously cited original using today's event, formal link and valid receipt."""
    seen: set[tuple[str, str]] = set()
    stamp = EncodeCompanyTime(cutoff)
    rows = retained.run("""SELECT d.*,c.code,e.event_key,e.field,e.published_at AS proof_time
        FROM company_field_evidence e
        JOIN company_field_result f USING(code,event_key,field)
        JOIN disclosures d ON d.source=e.source AND d.source_key=e.source_key AND d.record_hash=e.record_hash
            AND d.body_hash=e.body_hash
        JOIN disclosure_codes c ON c.disclosure_id=d.id AND c.code=e.code
        WHERE f.state='verified' AND f.applicable=1 AND d.source='cninfo' AND d.kind='announcement'
            AND d.body_checked=1 AND e.published_at<=?
            AND (SELECT COUNT(*) FROM disclosure_codes members WHERE members.disclosure_id=d.id)=1
        ORDER BY c.code,d.source_key,e.event_key,e.field""", (stamp,))
    for row in rows:
        check()
        key = (row["code"], row["source_key"])
        if key[0] not in codes or key in seen:
            continue
        disclosure = DecodeCompanyDisclosure(row)
        if EncodeCompanyTime(disclosure.published_at) != row["proof_time"]:
            continue
        linked = formal.run("""SELECT 1 FROM company_field_result f
            JOIN company_document_link l ON l.code=f.code AND l.source='cninfo' AND l.evidence_id=?
            JOIN company_input_receipt r ON r.code=l.code AND r.source=l.source AND r.source_key=l.evidence_id
                AND r.record_hash=l.record_hash
            WHERE f.code=? AND f.event_key=? AND f.field=? AND f.state IN ('verified','present_unverified') AND f.applicable=1
                AND l.record_hash=? AND l.title=? AND l.url=? AND l.published_at=? AND l.body_checked=1
                AND r.body_hash=? AND r.extraction_hash=? AND r.outcome='valid' AND r.published_at<=?
                AND NOT EXISTS (SELECT 1 FROM company_input_receipt other
                    WHERE other.code=r.code AND other.source=r.source AND other.source_key=r.source_key
                        AND other.extraction_hash=r.extraction_hash AND other.published_at<=?
                        AND (other.record_hash<>r.record_hash OR other.body_hash<>r.body_hash))
                AND EXISTS (SELECT 1 FROM company_risk_event ev JOIN company_risk_evidence re ON re.risk_id=ev.id
                    JOIN company_evidence_ref ref ON ref.id=re.evidence_id
                    WHERE ev.code=f.code AND ev.event_key=f.event_key AND ref.source=? AND ref.source_key=l.evidence_id
                    UNION ALL SELECT 1 FROM company_positive_event ev JOIN company_positive_evidence pe ON pe.positive_id=ev.id
                    JOIN company_evidence_ref ref ON ref.id=pe.evidence_id
                    WHERE ev.code=f.code AND ev.event_key=f.event_key AND ref.source=? AND ref.source_key=l.evidence_id)""",
            (disclosure.identity, key[0], row["event_key"], row["field"], disclosure.digest, disclosure.title,
             disclosure.url, row["proof_time"], row["body_hash"], extraction_hash, stamp, stamp,
             EVIDENCE_SOURCES["cninfo"], EVIDENCE_SOURCES["cninfo"]),
        ).fetchone()
        if linked is not None:
            seen.add(key)
            yield disclosure, row["body_hash"]


__all__ = ["ReadRetainedCompanyFieldMaterial"]
