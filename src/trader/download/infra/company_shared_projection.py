"""Project one sealed Company publication into five deterministic, allowlisted JSONL streams."""

from __future__ import annotations

import re
from collections import defaultdict
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from pathlib import Path

from trader.download.domain.company_document_links import CompanyPublishedEvidenceLink, CompanyRiskReceipt
from trader.download.domain.company_event_extraction import CompanyDocumentRiskRelevant
from trader.download.domain.company_events import (
    CompanyEventPolicy,
    CompanyPositiveEvent,
    CompanyRiskEvent,
    ContractMeasurements,
    RepurchaseMeasurements,
)
from trader.download.domain.company_evidence import CompanyFinancial
from trader.download.domain.company_exclusions import CompanyExclusion, CompanyExclusionReason, CompanyExclusionSource
from trader.download.domain.company_facts import CompanyFacts
from trader.download.domain.company_source_records import (
    CompanyFinancialScoringObservation,
    CompanyFinancialSourceValues,
)
from trader.download.infra.company_document_link_rows import ReadCompanyDocumentLinks
from trader.download.infra.company_evidence_adoption import ProjectCompanyEvidenceAdoptions
from trader.download.infra.company_fact_rows import ReadCompanyFactRows
from trader.download.infra.company_facts_index import CompanyPublicationIdentity, ReadCompanyPublicationIdentity
from trader.download.infra.company_facts_protocol import CompanyExtractionHash, EncodeCompanyTime, RequireCompanyTime
from trader.download.infra.company_facts_reader import ReadCompanyRiskReceipts
from trader.download.infra.company_facts_schema import COMPANY_FACTS_SCHEMA
from trader.download.infra.company_financial_observations import ReadCompanyFinancialScoringSelection
from trader.download.infra.company_financial_publication import (
    CompanyPublishedFinancialReference,
    ReadPublishedFinancialReferences,
)
from trader.download.infra.company_review_projection import (
    EMPTY_REVIEWS,
    CompanyReviewInputs,
    NoticeReview,
    ProjectFinancialReview,
    ProjectRatioReview,
)
from trader.download.infra.company_share_reader import ReadCompanyShare
from trader.download.infra.shared_projection_file import BuildProjectionFile, SharedProjectionFile
from trader.infra.serialization.canonical import ContentHash
from trader.infra.sqlite_connection import (
    EnsureSQLiteSchema,
    SQLiteConnection,
    SQLiteConnectionOptions,
    SQLiteSession,
    SQLiteTransaction,
)
from trader.infra.sqlite_policy import SQLiteIoPolicy
from trader.infra.sqlite_publication import VerifySQLiteFile


@dataclass(frozen=True, slots=True)
class CompanyProjection:
    publication: str
    cutoff: datetime
    files: tuple[SharedProjectionFile, ...]
    review_cutoff: datetime
    checked: tuple[tuple[str, datetime], ...]


def _reasons(facts: CompanyFacts, scope: str) -> list[str]:
    return sorted({item.reason_code for item in facts.review_reasons if item.scope == scope})


def _financial(
    facts: CompanyFacts, scoring: CompanyFinancialScoringObservation | None, conflict: bool,
    references: Mapping[CompanyFinancial, list[CompanyPublishedFinancialReference]],
    reviews: CompanyReviewInputs,
) -> dict[str, object]:
    # The three consumers can share an identical report. Matching periods alone do not identify a revision.
    roles: dict[CompanyFinancial, list[str]] = defaultdict(list)
    for role, candidate in (
        ("financial", facts.financial), ("latest_financial", facts.latest_financial),
        ("d25", scoring.observation.financial if scoring else None),
    ):
        if candidate is not None:
            roles[candidate].append(role)
    reports: list[dict[str, object]] = []
    for report, uses in roles.items():
        observed = scoring.observation if scoring is not None and "d25" in uses else None
        reports.append({
            "uses": uses, "report_date": report.report_date, "disclosed_at": report.published_at,
            "values": dict(CompanyFinancialSourceValues(report)),
            "formal_references": [{
                "fields": ref.fields, "adopted_at": ref.adopted_at, "supplier_sha256": ref.supplier_digest,
                "revision_sha256": ref.revision_digest, "original_sha256": ref.original_digest,
            } for ref in references.get(report, ())],
            "scoring_observation": {
                "record_sha256": observed.record_hash, "notice_at": observed.source_notice_at,
                "security_identity": observed.source_security_identity, "currency": observed.currency,
                "updated_at": observed.source_updated_at, "observed_at": observed.observed_at,
                "available_at": scoring.available_at,
            } if observed is not None and scoring is not None else None,
        })
    review = reviews.financial.get(facts.code)
    if review and any(report.report_date > review.report.report_date for report in roles):
        review = None
    if (review and scoring and scoring.observation.financial.report_date == review.report.report_date
            and scoring.observation.record_hash != review.digest and scoring.observation.observed_at >= review.observed_at):
        review = None
    return {
        "code": facts.code, "state": facts.financial_state.value, "reasons": _reasons(facts, "financial"),
        "review_only": ProjectFinancialReview(review),
        "formal_published_at": facts.published_at if facts.financial else None,
        "d25_state": "conflict" if conflict else "available" if scoring else "unavailable", "reports": reports,
    }


def _risk(event: CompanyRiskEvent, confirmed_at: datetime | None) -> dict[str, object]:
    plan = event.reduction_plan
    return {
        "event_id": event.event_id, "case_id": event.case_id, "confirmed_at": confirmed_at,
        "type": event.risk_type.value, "level": event.risk_level, "subject": event.subject_type.value,
        "first_disclosed_at": event.first_disclosed_at, "last_disclosed_at": event.last_disclosed_at,
        "status": event.status.value, "effective_at": event.effective_at, "expires_at": event.expires_at,
        "resolved_at": event.resolved_at, "evidence_ids": event.evidence_ids,
        "reduction": {
            "start_date": plan.planned_start_date, "end_date": plan.planned_end_date,
            "planned_pct": plan.planned_ratio_pct, "completed_at": plan.completion_disclosed_at,
        } if plan else None,
    }


def _positive(event: CompanyPositiveEvent) -> dict[str, object]:
    data = event.measurements
    measures: dict[str, object]
    if isinstance(data, ContractMeasurements):
        measures = {
            "amount_cny": data.contract_amount_cny, "annual_revenue_cny": data.reference_annual_revenue_cny,
            "revenue_report_date": data.reference_report_date, "revenue_disclosed_at": data.reference_disclosed_at,
            "amount_to_revenue_pct": data.amount_to_revenue_pct, "binding_confirmed": data.binding_confirmed,
            "amount_basis": data.amount_basis,
        }
    else:
        measures = {"actual_pct": data.actual_ratio_pct}
        if isinstance(data, RepurchaseMeasurements):
            measures["purpose"] = data.purpose.value
    return {
        "event_id": event.event_id, "not_eligible_reason": event.not_eligible_reason,
        "type": event.event_type.value, "level": event.positive_level, "subject": event.subject_type.value,
        "first_disclosed_at": event.first_disclosed_at, "last_disclosed_at": event.last_disclosed_at,
        "cancelled_at": event.cancelled_at, "status": event.status.value, "measurements": measures,
        "evidence_ids": event.evidence_ids,
        "milestones": [{"level": item.level, "qualified_at": item.qualified_at, "measured_pct": item.measurement_value_pct,
                        "evidence_id": item.evidence_id}
                       for item in sorted(event.level_milestones, key=lambda item: item.level)],
    }


def _events(
    connection: SQLiteConnection, facts: tuple[CompanyFacts, ...], include_positives: bool,
    receipts: tuple[CompanyRiskReceipt, ...], reviews: CompanyReviewInputs, review_cutoff: datetime,
    identity: CompanyPublicationIdentity,
) -> Iterable[dict[str, object]]:
    entries: list[tuple[str, str, dict[str, object]]] = []
    confirmed = {(item.code, item.event_id): item.confirmed_at for item in receipts}
    codes = {item.code for item in facts}
    recent = list(reviews.notices)
    # Updating another field of this issuer does not re-observe an older notice.
    links = connection.run("""
        SELECT d.code,d.published_at,r.published_at,d.record_hash,d.evidence_id,d.title
        FROM company_document_link d JOIN company_input_receipt r
          ON r.code=d.code AND r.source=d.source AND r.source_key=d.evidence_id AND r.record_hash=d.record_hash
        WHERE d.source='cninfo' AND d.body_checked=0 AND r.extraction_hash=?
          AND r.outcome IN ('valid','directory_observed') AND d.published_at<=r.published_at AND r.published_at<=?
        ORDER BY d.code,d.evidence_id
        """, (identity.extraction_hash, EncodeCompanyTime(identity.published_at)))
    for code, disclosed, seen, digest, key, title in links:
        if key.isdigit() and title.isprintable() and 0 < len(title) <= 200 and CompanyDocumentRiskRelevant(title):
            recent.append(NoticeReview(
                code, RequireCompanyTime(disclosed).date(), RequireCompanyTime(seen), digest, key, title,
            ))
    newest = {(row.code, row.evidence_id): row for row in sorted(recent, key=lambda row: row.observed_at)}
    for notice in newest.values():
        days = 120 if "业绩预告" in notice.title or "业绩快报" in notice.title else 7
        if notice.code in codes and notice.day >= review_cutoff.date() - timedelta(days=days):
            key = ContentHash(("notice", notice.code, notice.evidence_id, notice.digest))
            entries.append((notice.code, key, {
                "kind": "notice", "day": notice.day, "observed_at": notice.observed_at, "title": notice.title,
                "evidence_id": notice.evidence_id, "source_sha256": notice.digest,
            }))
    for issuer in facts:
        for risk in issuer.risk_events:
            fields = _risk(risk, confirmed.get((issuer.code, risk.event_id)))
            entries.append((issuer.code, ContentHash(("risk", risk.event_id)), {"kind": "risk", **fields}))
        if include_positives:
            for positive in issuer.positive_events:
                entries.append((issuer.code, ContentHash(("positive", positive.event_id)),
                                {"kind": "positive", **_positive(positive)}))
    for code, reason, stamp, source, key, digest in connection.run(
        "SELECT code,reason,effective_at,source,source_key,evidence_hash FROM company_exclusion"
    ):
        item = CompanyExclusion(code, CompanyExclusionReason(reason), RequireCompanyTime(stamp),
                                CompanyExclusionSource(source), key, digest)
        # Arbitrary upstream keys can contain private document references. Retain only public business identities.
        public_key = key if re.fullmatch(
            rf"(?:config:blacklist:{code}:[0-9a-zA-Z_.-]+|quote:{code}:[0-9T:.+-]+:(?:delisting|blacklist)"
            rf"|official-static:{code}:[0-9-]+)", key,
        ) else ContentHash(key)
        entries.append((item.code, ContentHash(("exclusion", reason, source, public_key)), {
            "kind": "exclusion", "reason": item.reason.name.lower(), "source": item.source.name.lower(),
            "source_key": public_key,
            "effective_at": item.effective_at, "evidence_sha256": item.evidence_hash.hex(),
        }))
    for code, event_key, fields in sorted(entries, key=lambda item: (item[0], item[1])):
        yield {"code": code, "event_key": event_key, **fields}


def _ratio_references(
    connection: SQLiteConnection, identity: CompanyPublicationIdentity,
) -> dict[tuple[str, str, date], list[str]]:
    """Keep only already paired formal digests. The formal database stores no separate pledge denominator."""
    references: dict[tuple[str, str, date], list[str]] = defaultdict(list)
    for code, policy, signature in connection.run("""
        SELECT r.code,r.policy_id,r.extraction_hash
        FROM company_input_receipt r JOIN company_input_receipt v
        ON v.code=r.code AND v.source=r.source AND v.source_key=r.source_key AND v.record_hash=r.record_hash
          AND v.body_hash=r.body_hash AND v.published_at<=r.published_at
        WHERE r.outcome='field_attempted' AND (r.policy_id GLOB 'pledge_snapshot:*' OR r.policy_id GLOB 'unlock_window:*')
          AND r.published_at<=? AND v.outcome='valid' AND v.extraction_hash=?
        ORDER BY r.code,r.policy_id
        """, (EncodeCompanyTime(identity.published_at), identity.extraction_hash)):
        tag, day, digest = policy.split(":")
        if len(signature) != 32 or digest != signature.hex():
            raise ValueError("company_ratio_reference_invalid")
        references[code, tag, date.fromisoformat(day)].append(digest)
    return references


def _coverage(
    facts: CompanyFacts, links: Iterable[CompanyPublishedEvidenceLink],
    identity: CompanyPublicationIdentity | None, include_positives: bool,
    review_cutoff: datetime,
) -> dict[str, object]:
    return {
        "code": facts.code,
        "publication": None if identity is None else {
            "sha256": identity.content_hash.hex(), "published_at": identity.published_at,
            "review_cutoff": review_cutoff,
            "extraction_sha256": identity.extraction_hash.hex(), "include_positives": include_positives,
        },
        "published_at": facts.published_at,
        "pending_document_count": facts.pending_document_count,
        "reviews": [{
            "scope": item.scope, "reason": item.reason_code, "evidence_id": item.evidence_id,
            "detected_at": item.detected_at,
        } for item in facts.review_reasons],
        "links": [{
            "source": link.source, "record_sha256": link.record_hash, "evidence_id": link.link.evidence_id,
            "title": link.link.title, "url": link.link.url, "published_at": link.link.published_at,
            "body_checked": link.link.body_checked,
        } for link in links],
        "announcement": {
            "state": facts.announcement_state.value, "checked_at": facts.checked_at,
            "start": facts.announcement_coverage_start, "end": facts.announcement_coverage_end,
            "reasons": _reasons(facts, "risk"),
        },
        "unlock": {
            "state": facts.unlock_state.value, "checked_at": facts.unlock_checked_at, "end": facts.unlock_coverage_end,
            "reasons": _reasons(facts, "unlock"),
        },
    }


def _unlocks(
    facts: tuple[CompanyFacts, ...], reviews: CompanyReviewInputs, proofs: Mapping[tuple[str, str, date], list[str]],
) -> Iterable[dict[str, object]]:
    planned: dict[str, set[date]] = defaultdict(set)
    for code, day in reviews.unlock:
        planned[code].add(day)
    for item in facts:
        formal = {row.day: row.ratio_pct for row in item.unlock_schedule}
        for day in sorted(formal.keys() | planned[item.code]):
            yield {
                "code": item.code, "day": day, "ratio_pct": formal.get(day),
                "proof_sha256": proofs.get((item.code, "unlock_window", item.unlock_coverage_end), [])
                                if day in formal and item.unlock_coverage_end else [],
                "review_only": ProjectRatioReview(reviews.unlock.get((item.code, day)), unlock=True),
            }


def _project(
    connection: SQLiteConnection, identity: CompanyPublicationIdentity, include_positives: bool, check: Callable[[], None],
    reviews: CompanyReviewInputs,
) -> CompanyProjection:
    codes = tuple(code for (code,) in connection.run("SELECT code FROM company_facts ORDER BY code"))
    population: list[CompanyFacts] = []
    for offset in range(0, len(codes), 512):
        check()
        population.extend(ReadCompanyFactRows(connection, codes[offset:offset + 512]))
    facts = ProjectCompanyEvidenceAdoptions(connection, population, identity.extraction_hash)
    links: dict[str, list[CompanyPublishedEvidenceLink]] = defaultdict(list)
    for link in ReadCompanyDocumentLinks(connection, codes):
        links[link.code].append(link)
    receipts = ReadCompanyRiskReceipts(connection, codes, identity.extraction_hash, check) if links else ()
    check()
    selection = ReadCompanyFinancialScoringSelection(connection, codes, identity.published_at, identity.extraction_hash)
    scoring = {row.observation.financial.code: row for row in selection.readable}
    conflicts = {code for code, _ in selection.conflicting_records}
    reports = tuple(report for item in facts for report in (item.financial, item.latest_financial) if report is not None)
    references: dict[CompanyFinancial, list[CompanyPublishedFinancialReference]] = defaultdict(list)
    for ref in ReadPublishedFinancialReferences(connection, reports, identity.published_at, identity.extraction_hash):
        references[ref.report].append(ref)
    ratios = _ratio_references(connection, identity)
    review_cutoff = reviews.latest(identity.published_at)
    files = (
        BuildProjectionFile("financial.jsonl", (_financial(item, scoring.get(item.code), item.code in conflicts, references, reviews)
                                   for item in facts), check),
        BuildProjectionFile("risks.jsonl",
                            _events(connection, facts, include_positives, receipts, reviews, review_cutoff, identity), check),
        BuildProjectionFile("pledge.jsonl", ({
            "code": item.code, "state": item.pledge_state.value, "reasons": _reasons(item, "pledge"),
            "day": item.pledge.day if item.pledge else None, "ratio_pct": item.pledge.ratio_pct if item.pledge else None,
            "denominator": None,
            "review_only": ProjectRatioReview(reviews.pledge.get(item.code)),
            "proof_sha256": ratios.get((item.code, "pledge_snapshot", item.pledge.day), []) if item.pledge else [],
        } for item in facts), check),
        BuildProjectionFile("unlock.jsonl", _unlocks(facts, reviews, ratios), check),
        BuildProjectionFile("coverage.jsonl", (
            _coverage(item, links.get(item.code, ()), identity if position == 0 else None, include_positives, review_cutoff)
            for position, item in enumerate(facts)
        ), check),
    )
    checked = tuple((row.code, row.checked_at) for row in facts
                    if row.announcement_coverage_end and row.announcement_coverage_end >= row.checked_at.date()
                    and not row.pending_document_count)
    return CompanyProjection(identity.content_hash.hex(), identity.published_at, files, review_cutoff, checked)


def ReadCompanyProjection(
    database: Path, *, event_policy: CompanyEventPolicy, sqlite_policy: SQLiteIoPolicy,
    include_positives: bool, cancel_requested: Callable[[], bool],
    reviews: CompanyReviewInputs = EMPTY_REVIEWS,
) -> CompanyProjection:
    """Only sealed facts may affect scores. Keep later review material separately dated."""
    def check() -> None:
        if cancel_requested():
            raise InterruptedError("company_projection_cancelled")

    initial = VerifySQLiteFile(database, sqlite_policy=sqlite_policy, file_only=True, check=check)
    # A checkpointed, isolated copy needs no SQLite side files. A sealed non-empty WAL must still be read.
    options = SQLiteConnectionOptions(read_only=True, query_only=True, immutable=initial.fingerprint.wal_size == 0)
    with SQLiteSession(database, options, sqlite_policy=sqlite_policy, cancel_requested=cancel_requested) as connection:
        with SQLiteTransaction(connection):
            EnsureSQLiteSchema(connection, COMPANY_FACTS_SCHEMA, exact=True)
            identity = ReadCompanyPublicationIdentity(connection)
            if identity is None or identity.extraction_hash != CompanyExtractionHash(event_policy):
                raise ValueError("company_projection_unsealed_or_incompatible")
            projection = _project(connection, identity, include_positives, check, reviews)
            final = VerifySQLiteFile(database, sqlite_policy=sqlite_policy, file_only=True, check=check, previous=initial)
            if initial != final:
                raise ValueError("company_projection_publication_changed")
    # Run the consumer's cross-file checks before replacing any part of the current batch.
    replay = ReadCompanyShare(
        {item.name: item.contents for item in projection.files}, cutoff=projection.review_cutoff, event_policy=event_policy,
        include_positives=include_positives, cancel_requested=cancel_requested,
    )
    if replay.publication_version() != projection.publication or replay.published_at != projection.cutoff:
        raise ValueError("company_projection_replay_mismatch")
    return projection


__all__ = ["CompanyProjection", "ReadCompanyProjection"]
