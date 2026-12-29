"""Join closed supplier observations to independently retained issuer originals."""

from __future__ import annotations

import re
from collections.abc import Callable
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

from trader.download.domain.company_evidence import CompanyRatio, EvidenceMarket
from trader.download.domain.company_pledge import (
    ConfirmCompanyPledgeSummary,
    IsCompanyPledgeRevision,
    IsCompanyPledgeSummaryNotice,
)
from trader.download.infra.company_fact_inputs import (
    CompanyRevisionRange,
    ReadCompanyRevisionWindow,
    ReadRetainedCompanyDocument,
)
from trader.infra.serialization.canonical_codec import CanonicalDigest
from trader.infra.sqlite_connection import SQLiteConnection


@dataclass(frozen=True, slots=True)
class CompanyPledgeAdmission:
    ratio: CompanyRatio
    source: str
    source_key: str
    record_hash: str
    body_hash: bytes
    evidence_digest: str


def PrepareCompanyPledgeAdmissions(
    collected: SQLiteConnection,
    observations: tuple[CompanyRatio, ...],
    *,
    day: date,
    cutoff: datetime,
    read_document: Callable[[bytes], str],
    check: Callable[[], None],
) -> tuple[CompanyPledgeAdmission, ...]:
    """Only an explicit row in the frozen batch can attest a zero or positive ratio."""
    if cutoff.utcoffset() is None:
        raise ValueError("company_pledge_admission_cutoff_invalid")
    cutoff = cutoff.astimezone(ZoneInfo("Asia/Shanghai"))
    if not cutoff.date() - timedelta(days=365) <= day <= cutoff.date():
        return ()
    by_code: dict[str, CompanyRatio] = {}
    disputed: set[str] = set()
    for observation in observations:
        if observation.code in by_code or observation.day != day:
            disputed.add(observation.code)
        by_code[observation.code] = observation
    if not by_code:
        return ()

    # Count competing notices even when their original or extraction is missing.
    notices: dict[str, tuple[int, bytes]] = {}
    rows = collected.run(
        """SELECT c.code,d.id,d.title,x.payload_hash FROM disclosures d
           JOIN disclosure_codes c ON c.disclosure_id=d.id
           LEFT JOIN document_extractions x ON x.disclosure_id=d.id AND x.record_hash=d.record_hash AND x.method='text'
           WHERE d.kind='announcement' AND d.published_at>=? AND d.published_at<=? AND d.title LIKE '%质%押%'""",
        (day.isoformat(), cutoff.isoformat()),
    )
    for code, identity, title, payload_hash in rows:
        check()
        if code not in by_code or code in disputed:
            continue
        if IsCompanyPledgeRevision(title):
            disputed.add(code)
        elif IsCompanyPledgeSummaryNotice(title):
            if code in notices or not isinstance(payload_hash, bytes) or len(payload_hash) != 32:
                disputed.add(code)
            else:
                notices[code] = identity, payload_hash

    verified: list[CompanyPledgeAdmission] = []
    directories: dict[str, tuple[CompanyRevisionRange, ...]] = {}
    for code in sorted(notices.keys() - disputed):
        check()
        market = EvidenceMarket(code)
        if market not in directories:
            directories[market] = ReadCompanyRevisionWindow(
                collected,
                market,
                day,
                cutoff,
            )
        if not directories[market]:
            continue
        identity, payload_hash = notices[code]
        retained = ReadRetainedCompanyDocument(
            collected,
            identity,
            code,
            cutoff,
            read_document,
            check,
        )
        if retained is None:
            continue
        document, body_hash = retained
        original = document.disclosure
        if not any(item.covers_disclosure(original.published_at) for item in directories[market]):
            continue
        measurement = ConfirmCompanyPledgeSummary(document, by_code[code], cutoff)
        if measurement is None or not re.fullmatch(r"[0-9a-f]{64}", original.digest):
            continue
        digest = CanonicalDigest(
            (by_code[code], measurement, original, body_hash.hex(), payload_hash.hex(), directories[market])
        )
        verified.append(CompanyPledgeAdmission(
            CompanyRatio(code, day, float(measurement.ratio_pct)),
            original.source,
            original.identity,
            original.digest,
            body_hash,
            digest,
        ))
    return tuple(verified)


__all__ = [
    "CompanyPledgeAdmission",
    "PrepareCompanyPledgeAdmissions",
]
