"""Reconcile exact supplier query bounds with independent issuer evidence."""

from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import date, datetime, time, timedelta
from typing import Literal

from trader.download.domain.company_events import CompanyDataState
from trader.download.domain.company_evidence import CompanyRatio, EvidenceMarket
from trader.download.domain.company_facts import CompanyFacts
from trader.download.domain.company_pledge import IsCompanyPledgePublicationVisible, IsCompanyPledgeSummaryNotice
from trader.download.domain.company_sync import CompanySyncRoundScope
from trader.download.domain.company_unlock_notice import (
    ConfirmCompanyUnlockWindow,
    IsCompanyCapitalChangeNotice,
    IsCompanyUnlockListingNotice,
    IsCompanyUnlockScheduleNotice,
)
from trader.download.infra.company_fact_inputs import ReadCompanyRevisionWindow, ReadRetainedCompanyDocument
from trader.download.infra.company_facts_index import CompanyInputReceipt
from trader.download.infra.company_pledge import PrepareCompanyPledgeAdmissions
from trader.download.infra.company_sync_inputs import CompanyRatioPageDigest
from trader.infra.serialization.canonical_codec import CanonicalDigest
from trader.infra.sqlite_connection import SQLiteConnection


@dataclass(frozen=True, slots=True)
class CompanyRatioProof:
    code: str
    component: Literal["pledge", "unlock"]
    day: date
    values: tuple[CompanyRatio, ...]
    key: str
    record: str
    body: bytes
    digest: str


@dataclass(frozen=True, slots=True)
class CompanyRatioInputGaps:
    """Missing inputs only. A matching original still requires independent verification."""

    pledge: tuple[str, ...]
    unlock: tuple[str, ...]


def CompanyRatioQueryDigest(
    raw: SQLiteConnection, scope: CompanySyncRoundScope, component: Literal["pledge", "unlock"],
    eligible: tuple[str, ...], start: date, end: date,
) -> str | None:
    """A retained page prefix, filtered-out issuer or shorter request cannot certify absence."""
    pages = raw.run("""SELECT p.page,p.pages,p.total,p.raw_count,p.decoded_hash,t.input_hash,t.accepted
        FROM company_source_page p JOIN company_source_task t ON t.scope=p.scope
        AND t.family='ratio_query:'||p.component AND t.task=CAST(p.page AS TEXT) AND t.accepted BETWEEN 0 AND p.raw_count
        WHERE p.scope=? AND p.component=? ORDER BY p.page""", (scope.identity, component)).fetchall()
    if not pages or len(pages) != pages[0][1]:
        return None
    total = pages[0][2]
    if len(pages) != max(1, (total + 499) // 500):
        return None
    observed = raw.run("""SELECT code,day,ratio FROM company_ratio_observation
        WHERE scope=? AND component=? ORDER BY day,code""", (scope.identity, component))
    for index, row in enumerate(pages):
        retained = tuple(CompanyRatio(code, date.fromisoformat(day), value)
                         for code, day, value in observed.fetchmany(row[6])) if row[6] else ()
        if (tuple(row[:4]) != (index + 1, len(pages), total, min(500, total - 500 * index))
            or row[6] != len(retained) or not any(
                row[5] == CompanyRatioPageDigest(start, end, population, row[4], retained)
                for population in (eligible, None)
            )):
            return None
    if observed.fetchone() is not None:
        return None
    return CanonicalDigest((scope.identity, component, start, end, tuple(row[5] for row in pages)))


def ReadCompanyRatioInputGaps(
    raw: SQLiteConnection, scope: CompanySyncRoundScope, eligible: tuple[str, ...],
    *, unlock_days: int, check: Callable[[], None],
) -> CompanyRatioInputGaps:
    """Separate incomplete page proofs, absent observations and missing retained issuer text."""
    if not eligible:
        return CompanyRatioInputGaps((), ())
    cutoff = scope.cutoff
    end = cutoff.date() + timedelta(days=unlock_days)
    snapshot = raw.run("SELECT day FROM company_pledge_day WHERE scope=?", (scope.identity,)).fetchone()
    day = date.fromisoformat(snapshot[0]) if snapshot is not None else None
    pledge_closed = day is not None and CompanyRatioQueryDigest(raw, scope, "pledge", eligible, day, day) is not None
    unlock_closed = CompanyRatioQueryDigest(raw, scope, "unlock", eligible, cutoff.date(), end) is not None
    population = frozenset(eligible)
    summaries: set[str] = set()
    listings: set[str] = set()
    schedules = set(eligible) if unlock_closed else set()
    unsupported = False
    for component, code, count, minimum in raw.run("""
        SELECT component,code,COUNT(*),MIN(ratio) FROM company_ratio_observation
        WHERE scope=? GROUP BY component,code""", (scope.identity,)):
        if code not in population:
            continue
        if component == "pledge" and pledge_closed:
            summaries.add(code)
        elif component == "unlock" and unlock_closed:
            schedules.discard(code)
            if count == 1 and minimum > 0:
                listings.add(code)
            else:
                unsupported = True
    missing_observation = pledge_closed and summaries != population
    for code, title, stamp in raw.run("""
        SELECT c.code,d.title,d.published_at FROM company_document_requirements required
        CROSS JOIN disclosures d ON d.id=required.disclosure_id
        CROSS JOIN disclosure_codes c ON c.disclosure_id=d.id
        JOIN document_extractions x ON x.disclosure_id=d.id AND x.record_hash=d.record_hash AND x.method='text'
        WHERE d.source='cninfo' AND d.kind='announcement' AND d.body_checked=1 AND d.body_retained=1
        AND d.published_at BETWEEN ? AND ? AND (d.title LIKE '%限%售%' OR d.title LIKE '%质%押%')
        AND (SELECT COUNT(*) FROM disclosure_codes members WHERE members.disclosure_id=d.id)=1""",
        ((cutoff.date() - timedelta(days=365)).isoformat(), cutoff.isoformat())):
        check()
        published = datetime.fromisoformat(stamp)
        if published.date() == cutoff.date() and published.time() == time.min:
            continue
        if code in summaries and day is not None and IsCompanyPledgeSummaryNotice(title) and IsCompanyPledgePublicationVisible(
            published, day, cutoff
        ):
            summaries.remove(code)
        if code in listings and IsCompanyUnlockListingNotice(title):
            listings.remove(code)
        if code in schedules and IsCompanyUnlockScheduleNotice(title):
            schedules.remove(code)
    return CompanyRatioInputGaps(
        tuple(gap for missing, gap in (
            (not pledge_closed, "pledge_query_unverified"),
            (missing_observation, "pledge_observation_missing"),
            (bool(summaries), "pledge_summary_missing"),
        ) if missing),
        tuple(gap for missing, gap in (
            (not unlock_closed, "unlock_query_unverified"),
            (unsupported, "unlock_observations_unsupported"),
            (bool(listings), "unlock_listing_missing"),
            (bool(schedules), "unlock_schedule_missing"),
        ) if missing),
    )


def PrepareCompanyRatioProofs(
    raw: SQLiteConnection, scope: CompanySyncRoundScope, eligible: tuple[str, ...], selected: frozenset[str],
    *, unlock_days: int, check: Callable[[], None], read_document: Callable[[bytes], str],
) -> tuple[CompanyRatioProof, ...]:
    proofs: list[CompanyRatioProof] = []
    cutoff = scope.cutoff
    snapshot = raw.run("SELECT day FROM company_pledge_day WHERE scope=?", (scope.identity,)).fetchone()
    if snapshot is not None:
        day = date.fromisoformat(snapshot[0])
        batch = CompanyRatioQueryDigest(raw, scope, "pledge", eligible, day, day)
        if batch is not None:
            observations = tuple(CompanyRatio(code, date.fromisoformat(stamp), ratio) for code, stamp, ratio in raw.run(
                "SELECT code,day,ratio FROM company_ratio_observation WHERE scope=? AND component='pledge'",
                (scope.identity,)) if code in selected)
            for proof in PrepareCompanyPledgeAdmissions(raw, observations, day=day, cutoff=cutoff,
                    check=check, read_document=read_document):
                proofs.append(CompanyRatioProof(proof.ratio.code, "pledge", day, (proof.ratio,), proof.source_key,
                    proof.record_hash, proof.body_hash, CanonicalDigest((batch, proof.evidence_digest))))

    end = cutoff.date() + timedelta(days=unlock_days)
    batch = CompanyRatioQueryDigest(raw, scope, "unlock", eligible, cutoff.date(), end)
    if batch is None:
        return tuple(proofs)
    candidates = raw.run("""SELECT c.code,d.id,d.title,d.published_at,x.payload_hash
        FROM company_document_requirements required CROSS JOIN disclosures d ON d.id=required.disclosure_id
        CROSS JOIN disclosure_codes c ON c.disclosure_id=d.id
        JOIN document_extractions x ON x.disclosure_id=d.id AND x.record_hash=d.record_hash AND x.method='text'
        WHERE d.source='cninfo' AND d.kind='announcement' AND d.body_checked=1 AND d.body_retained=1
        AND d.published_at BETWEEN ? AND ? AND d.title LIKE '%限%售%' ORDER BY c.code,d.published_at DESC""",
        ((cutoff.date() - timedelta(days=365)).isoformat(), cutoff.isoformat()))
    seen: set[str] = set()
    for code, identity, title, published, payload in candidates:
        if code not in selected or code in seen or not (IsCompanyUnlockListingNotice(title) or IsCompanyUnlockScheduleNotice(title)):
            continue
        check()
        seen.add(code)
        rows = tuple(CompanyRatio(code, date.fromisoformat(stamp), ratio) for stamp, ratio in raw.run(
            "SELECT day,ratio FROM company_ratio_observation WHERE scope=? AND component='unlock' AND code=? ORDER BY day",
            (scope.identity, code)))
        if (not isinstance(payload, bytes) or len(payload) != 32 or len(rows) != int(IsCompanyUnlockListingNotice(title))
            or _capital_change(raw, code, identity, published[:10], cutoff)):
            continue
        window = ReadCompanyRevisionWindow(raw, EvidenceMarket(code), date.fromisoformat(published[:10]), cutoff)
        if not any(item.covers_disclosure(datetime.fromisoformat(published)) for item in window):
            continue
        retained = ReadRetainedCompanyDocument(raw, identity, code, cutoff, read_document, check)
        if retained is None:
            continue
        document, body = retained
        values = ConfirmCompanyUnlockWindow(document, rows, cutoff, end)
        original = document.disclosure
        if values is None or len(original.digest) != 64 or any(c not in "0123456789abcdef" for c in original.digest):
            continue
        digest = CanonicalDigest((batch, rows, values, original, body.hex(), payload.hex(), window))
        proofs.append(CompanyRatioProof(code, "unlock", end, values, original.identity, original.digest, body, digest))
    return tuple(proofs)


def _capital_change(raw: SQLiteConnection, code: str, identity: int, start: str, cutoff: datetime) -> bool:
    """A later plan or change of capital invalidates a single-notice reconciliation."""
    titles = raw.run("""SELECT d.title FROM disclosure_codes c CROSS JOIN disclosures d ON d.id=c.disclosure_id
        WHERE c.code=? AND d.kind='announcement' AND d.id<>? AND d.published_at BETWEEN ? AND ?""",
        (code, identity, start, cutoff.isoformat()))
    return any(IsCompanyCapitalChangeNotice(title) for title, in titles)


def ApplyCompanyRatioProofs(
    formal: SQLiteConnection, facts: CompanyFacts, proofs: tuple[CompanyRatioProof, ...],
    cutoff: datetime, extraction_hash: bytes, previous_proofs: frozenset[str],
) -> tuple[CompanyFacts, tuple[CompanyInputReceipt, ...]]:
    previous = facts
    receipts: list[CompanyInputReceipt] = []
    confirmed: set[str] = set()
    for proof in proofs:
        if proof.code != facts.code:
            raise ValueError("company_ratio_proof_issuer_mismatch")
        if formal.run("""SELECT 1 FROM company_input_receipt WHERE code=? AND source='cninfo' AND source_key=?
            AND outcome='valid' AND record_hash=? AND body_hash<>? LIMIT 1""",
            (facts.code, proof.key, proof.record, proof.body)).fetchone() is not None:
            continue
        if proof.component == "pledge":
            value, = proof.values
            if (facts.pledge is not None and (facts.pledge.day > proof.day or facts.pledge.day == proof.day and facts.pledge != value)
                or any(review.scope == "pledge" for review in facts.review_reasons)):
                continue
            facts = replace(facts, pledge=value, pledge_state=CompanyDataState.COMPLETE)
            tag = "pledge_snapshot"
        else:
            pending = tuple(review for review in facts.review_reasons if review.scope == "unlock")
            if any(review.reason_code != "window_incomplete" or review.evidence_id != proof.key for review in pending):
                continue
            published_unlocks = tuple(row for row in facts.unlock_schedule if cutoff.date() <= row.day <= proof.day)
            if published_unlocks and published_unlocks != proof.values:
                # A previously published single listing carried only the rounded disclosure.
                # Refine it only with the very same original and a reconciled share table.
                if (not pending or len(published_unlocks) != 1 or len(proof.values) != 1 or published_unlocks[0].day != proof.values[0].day
                    or formal.run("""SELECT 1 FROM company_input_receipt WHERE code=? AND source='cninfo' AND source_key=?
                        AND outcome='valid' AND record_hash=? AND body_hash=? AND extraction_hash=?""",
                        (facts.code, proof.key, proof.record, proof.body, extraction_hash)).fetchone() is None):
                    continue
            facts = replace(facts, unlock_schedule=proof.values, unlock_state=CompanyDataState.COMPLETE,
                unlock_checked_at=cutoff, unlock_coverage_end=proof.day,
                review_reasons=tuple(review for review in facts.review_reasons if review.scope != "unlock"))
            tag = "unlock_window"
        confirmed.add(proof.component)
        policy = f"{tag}:{proof.day}:{proof.digest}"
        receipts.extend((
            CompanyInputReceipt("cninfo", proof.key, facts.code, proof.record, extraction_hash, proof.body, cutoff, "valid", tag),
            CompanyInputReceipt("cninfo", proof.key, facts.code, proof.record, bytes.fromhex(proof.digest),
                proof.body, cutoff, "field_attempted", policy),
        ))
    # Keep the last proven values and their dates when this source is no longer sufficient.
    if "pledge" in previous_proofs - confirmed and facts.pledge_state is CompanyDataState.COMPLETE:
        facts = replace(facts, pledge_state=CompanyDataState.PARTIAL)
    if "unlock" in previous_proofs - confirmed and facts.unlock_state is CompanyDataState.COMPLETE:
        facts = replace(facts, unlock_state=CompanyDataState.PARTIAL)
    if facts != previous:
        facts = replace(facts, published_at=cutoff)
    return facts, tuple(receipts)


__all__ = [
    "ApplyCompanyRatioProofs", "CompanyRatioInputGaps", "CompanyRatioProof", "CompanyRatioQueryDigest",
    "PrepareCompanyRatioProofs", "ReadCompanyRatioInputGaps",
]
