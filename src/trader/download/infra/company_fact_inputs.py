"""Current raw-row codecs and explicit coverage comparisons."""

from __future__ import annotations

import hashlib
import sqlite3
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from typing import Literal, cast
from zoneinfo import ZoneInfo

from trader.download.domain.company_evidence import CompanyDocument, Disclosure
from trader.infra.sqlite_connection import SQLiteConnection


def DecodeCompanyDisclosure(row: sqlite3.Row) -> Disclosure:
    return Disclosure(
        row["source"],
        row["source_key"],
        (row["code"],),
        row["title"],
        datetime.fromisoformat(row["published_at"]),
        row["url"],
        row["record_hash"],
        cast(Literal["announcement", "news"], row["kind"]),
    )

def CompanyCoverageComplete(ranges: Sequence[sqlite3.Row], start: date, end: date) -> bool:
    frontier = start
    for row in ranges:
        if date.fromisoformat(row[0]) <= frontier:
            frontier = max(frontier, date.fromisoformat(row[1]) + timedelta(days=1))
    return frontier > end


@dataclass(frozen=True, slots=True)
class CompanyRevisionRange:
    start: date
    end: date
    checked_at: datetime
    received: int

    def covers_disclosure(self, at: datetime) -> bool:
        return self.received > 0 and self.start <= at.astimezone(ZoneInfo("Asia/Shanghai")).date() <= self.end


def ReadCompanyRevisionWindow(
    collected: SQLiteConnection,
    market: str,
    start: date,
    cutoff: datetime,
) -> tuple[CompanyRevisionRange, ...]:
    """Return only consecutive, closed directory ranges up to the current Shanghai cutoff."""
    if cutoff.utcoffset() is None:
        return ()
    cutoff = cutoff.astimezone(ZoneInfo("Asia/Shanghai"))
    if start > cutoff.date():
        return ()
    # A targeted issuer lookup does not prove that corrections were checked.
    ranges = collected.run(
        """SELECT c.start_date,c.end_date,c.checked_at,p.received_rows FROM coverage c
        JOIN partitions p USING (market,start_date,end_date)
        JOIN disclosure_query_contracts t USING (market,start_date,end_date)
        WHERE c.market=? AND c.end_date>=? AND c.end_date<=? AND c.checked_at<=?
        AND (substr(c.checked_at,1,10)>c.end_date OR c.checked_at=?)
        AND t.scope='' AND t.filter_identity='all_announcements' AND t.page_size=30
        AND p.checked_at=c.checked_at AND p.is_complete=1 AND p.failure=''
        AND p.received_rows=p.expected_rows AND p.expected_rows>=0
        AND NOT EXISTS (SELECT 1 FROM disclosure_queries q LEFT JOIN disclosure_query_contracts t
            USING (market,start_date,end_date,scope)
            WHERE q.market=c.market AND q.start_date=c.start_date AND q.end_date=c.end_date
            AND (q.is_complete<>1 OR q.failure<>'' OR q.expected_rows IS NULL OR q.expected_rows<0
                 OR q.received_rows<>q.expected_rows OR t.scope IS NULL
                 OR t.filter_identity<>'all_announcements' OR t.page_size<>30))
        ORDER BY c.start_date,c.end_date""",
        (market, start.isoformat(), cutoff.date().isoformat(), cutoff.isoformat(), cutoff.isoformat()),
    ).fetchall()
    if not CompanyCoverageComplete(ranges, start, cutoff.date()):
        return ()
    return tuple(CompanyRevisionRange(date.fromisoformat(row[0]), date.fromisoformat(row[1]),
        datetime.fromisoformat(row[2]), row[3]) for row in ranges)


def ReadRetainedCompanyDocument(
    collected: SQLiteConnection,
    identity: int,
    code: str,
    cutoff: datetime,
    read_document: Callable[[bytes], str],
    check: Callable[[], None],
) -> tuple[CompanyDocument, bytes] | None:
    """Read a single issuer's unchanged original with its matching extraction at the cutoff."""
    row = collected.run("""SELECT d.*,c.code FROM disclosures d JOIN disclosure_codes c ON c.disclosure_id=d.id
        WHERE d.id=? AND c.code=? AND d.body_checked=1 AND d.body_retained=1
        AND (SELECT COUNT(*) FROM disclosure_codes m WHERE m.disclosure_id=d.id)=1
        AND EXISTS(SELECT 1 FROM document_extractions x WHERE x.disclosure_id=d.id AND x.record_hash=d.record_hash
                   AND x.extracted_at>=d.published_at AND x.extracted_at<=?)
        AND NOT EXISTS(SELECT 1 FROM document_supersessions s WHERE s.disclosure_id=d.id OR s.replacement_id=d.id)""",
        (identity, code, cutoff.isoformat())).fetchone()
    if row is None:
        return None
    digest = row["body_hash"]
    if not isinstance(digest, bytes) or len(digest) != 32:
        return None
    check()
    try:
        body = read_document(digest)
    except InterruptedError:
        raise
    except (OSError, ValueError, EOFError):
        return None
    check()
    if hashlib.sha256(body.encode()).digest() != digest:
        return None
    return CompanyDocument(DecodeCompanyDisclosure(row), body, True), digest


def BindCompanyEvidenceSource(sources: dict[str, str], key: str, source: str) -> None:
    previous = sources.get(key)
    if previous is not None and previous != source:
        raise ValueError("company_evidence_source_ambiguous")
    sources[key] = source

__all__ = [
    "DecodeCompanyDisclosure",
    "CompanyCoverageComplete",
    "ReadCompanyRevisionWindow",
    "CompanyRevisionRange",
    "ReadRetainedCompanyDocument",
    "BindCompanyEvidenceSource",
]
