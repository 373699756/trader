"""Retain report inputs unless a committed current report ends their sole financial use."""

from __future__ import annotations

import json
from collections.abc import Callable, Sequence
from datetime import date, datetime

from trader.download.domain.company_event_extraction import CompanyDocumentNeedsReview
from trader.download.domain.company_events import CompanyDataState, ContractMeasurements
from trader.download.domain.company_facts import CompanyFacts
from trader.download.domain.company_financial_report import CompanyFinancialTitlePeriods
from trader.download.domain.company_source_records import (
    CompanyFinancialSourceObservation,
    CompanyFinancialSourceValues,
)
from trader.download.domain.company_sync import CompanySyncInterrupted
from trader.download.infra.company_fact_rows import ReadCompanyFactRows
from trader.download.infra.company_facts_index import CompanyPublicationIdentity, ReadCompanyPublicationIdentity
from trader.download.infra.company_facts_protocol import DATA_STATES, EVIDENCE_SOURCES, EncodeCompanyDate
from trader.download.infra.company_financial_observations import (
    ReadCommittedCompanyFinancialReports,
    ReadCompanyFinancialScoringSelection,
)
from trader.download.infra.company_financial_publication import (
    FindCompanyFinancialRevisionConflict,
    IsCompanyFinancialDirectoryEvidence,
    IsCompanyFinancialOriginal,
    ReadCompanyFinancialIssuerEvidence,
    ReadCompanyFinancialRevisionNotices,
)
from trader.infra.sqlite_connection import SQLiteConnection


def CompanyFinancialOnlyReportPeriod(title: str) -> date | None:
    """Identify a plain, standalone report eligible for the existing financial-use audit."""
    periods = CompanyFinancialTitlePeriods(title)
    if len(periods) != 1 or CompanyDocumentNeedsReview(title):
        return None
    period = next(iter(periods))
    return period if IsCompanyFinancialOriginal(title, period) else None


def _confirmed_reports(
    collected: SQLiteConnection,
    formal: SQLiteConnection,
    batch: Sequence[str],
    observed_at: datetime,
    parent: CompanyPublicationIdentity,
    *,
    daily_candidate: bool,
) -> tuple[CompanyFacts, ...]:
    population = ReadCompanyFactRows(formal, batch)
    facts = tuple(
        fact for fact in population
        if fact.financial_state is CompanyDataState.COMPLETE
        and fact.financial is not None and fact.financial == fact.latest_financial
        and fact.financial.published_at <= fact.published_at <= parent.published_at
        and fact.financial.report_date <= observed_at.date()
        and all(value is not None for _, value in CompanyFinancialSourceValues(fact.financial))
    )
    partial = tuple(
        fact for fact in population
        if fact.financial_state is CompanyDataState.PARTIAL
        and fact.financial is not None and fact.latest_financial is not None
        and fact.latest_financial.published_at <= fact.published_at <= parent.published_at
        and fact.latest_financial.report_date < fact.latest_financial.published_at.date()
        and fact.latest_financial.published_at.date() < observed_at.date()
        and any(value is not None for _, value in CompanyFinancialSourceValues(fact.latest_financial))
        and not any(reason.scope == "financial" and reason.reason_code == "revision_pending" for reason in fact.review_reasons)
    ) if daily_candidate else ()
    reports = ReadCommittedCompanyFinancialReports(formal, tuple(fact.code for fact in (*facts, *partial)),
                                                    parent.published_at, parent.extraction_hash)
    latest = {report.code: report for report in reports}
    confirmed = []
    for fact in facts:
        report = fact.financial
        assert report is not None
        if latest.get(fact.code) == report:
            if (not ReadCompanyFinancialRevisionNotices(collected, report, observed_at)
                and FindCompanyFinancialRevisionConflict(collected, formal, report, observed_at) is None):
                confirmed.append(fact)
                continue
        elif fact.code in latest and latest[fact.code].report_date >= report.report_date:
            continue
        issuer = ReadCompanyFinancialIssuerEvidence(collected, formal, report, observed_at, parent.extraction_hash)
        if issuer is not None and issuer.supplier_report == report:
            confirmed.append(fact)
    if partial:
        scoring = ReadCompanyFinancialScoringSelection(formal, tuple(fact.code for fact in partial),
                                                       parent.published_at, parent.extraction_hash)
        disputed = {code for code, _ in scoring.conflicting_records}
        selected = {item.observation.financial.code: item.observation.financial.report_date for item in scoring.readable}
        for fact in partial:
            report = fact.latest_financial
            assert report is not None
            if (fact.code in disputed or selected.get(fact.code, report.report_date) != report.report_date
                or ReadCompanyFinancialRevisionNotices(collected, report, observed_at)):
                continue
            # A supplier scoring observation alone is not a formal report. Require
            # the current issuer chain or the exact committed report and revision.
            if latest.get(fact.code) == report:
                if FindCompanyFinancialRevisionConflict(collected, formal, report, observed_at) is None:
                    confirmed.append(fact)
                continue
            if fact.code in latest and latest[fact.code].report_date >= report.report_date:
                continue
            issuer = ReadCompanyFinancialIssuerEvidence(collected, formal, report, observed_at, parent.extraction_hash)
            if (issuer is not None and issuer.supplier_report.code == report.code
                and issuer.supplier_report.report_date == report.report_date
                and issuer.supplier_report.published_at.date() == report.published_at.date()):
                confirmed.append(fact)
    return tuple(confirmed)


def _can_retire_period(collected: SQLiteConnection, fact: CompanyFacts, period: date,
                       disclosed_at: datetime, observed_at: datetime) -> bool:
    report = fact.latest_financial
    partial = fact.financial_state is CompanyDataState.PARTIAL
    if (report is None or fact.financial is None or period == fact.financial.report_date
        or period >= report.report_date or period >= disclosed_at.date()
        or disclosed_at > report.published_at or partial and disclosed_at.date() == report.published_at.date()):
        return False
    if period.month == 12 and any(
        isinstance(event.measurements, ContractMeasurements)
        and event.measurements.reference_report_date in (None, period)
        for event in fact.positive_events
    ):
        return False
    if partial:
        # Registration and targeted lookups must agree on the old version.
        # A second version or a differing supplier anchor keeps the original.
        versions = collected.run(
            """SELECT notice_at,updated_at FROM company_financial_observation
               WHERE code=? AND report_date=? AND observed_at<=? LIMIT 2""",
            (fact.code, period.isoformat(), observed_at.isoformat()),
        ).fetchall()
        if len(versions) > 1 or any(
            updated is None or notice[:10] != disclosed_at.date().isoformat() or updated[:10] != notice[:10]
            for notice, updated in versions
        ):
            return False
    return not _has_revision(collected, fact.code, period, observed_at, unique_original=partial)


_STANDALONE = """
    (SELECT COUNT(*) FROM disclosure_codes m WHERE m.disclosure_id=d.id)=1
    AND NOT EXISTS(SELECT 1 FROM company_material_dependencies m WHERE m.disclosure_id=d.id)
    AND NOT EXISTS(SELECT 1 FROM company_field_repairs r WHERE r.disclosure_id=d.id AND r.state<>'complete')
    AND NOT EXISTS(SELECT 1 FROM document_link_candidates l WHERE l.source=d.source AND l.source_key=d.source_key)
    AND NOT EXISTS(SELECT 1 FROM document_contract_link_rules l WHERE l.source=d.source AND l.source_key=d.source_key)
    AND NOT EXISTS(SELECT 1 FROM document_supersessions s WHERE s.disclosure_id=d.id OR s.replacement_id=d.id)
    AND NOT EXISTS(SELECT 1 FROM document_announcement_numbers n WHERE n.disclosure_id=d.id)"""


def _has_document_use(collected: SQLiteConnection, formal: SQLiteConnection, source: str, key: str, code: str) -> bool:
    return (source not in EVIDENCE_SOURCES or collected.run(
        "SELECT 1 FROM document_link_candidates WHERE instr(payload,?)>0 LIMIT 1",
        (json.dumps(key, ensure_ascii=False),),
    ).fetchone() is not None or _has_formal_use(formal, source, key, code))


def _has_checkpoint(collected: SQLiteConnection, source: str, key: str) -> bool:
    return collected.run(
        """SELECT 1 FROM disclosures d WHERE d.source=? AND d.source_key=? AND
           (d.body_checked=1 OR d.body_retained=1
            OR EXISTS(SELECT 1 FROM document_tasks t WHERE t.source=d.source AND t.source_key=d.source_key)
            OR EXISTS(SELECT 1 FROM document_retries r WHERE r.disclosure_id=d.id)
            OR EXISTS(SELECT 1 FROM company_recovered_input i WHERE i.source=d.source AND i.source_key=d.source_key))""",
        (source, key),
    ).fetchone() is not None


def ReadUnusedCompanyFinancialTargets(
    collected: SQLiteConnection,
    formal: SQLiteConnection,
    targets: Sequence[CompanyFinancialSourceObservation],
    observed_at: datetime,
    extraction_hash: bytes,
    *,
    cancel_requested: Callable[[], bool] | None,
    daily_candidate: bool = False,
) -> frozenset[str]:
    """Check the latest row per issuer in a lagging batch, including originals not yet indexed."""
    _check_cancelled(cancel_requested)
    selected = {item.financial.code: item for item in targets}
    if not selected or len(selected) != len(targets):
        return frozenset()
    periods = {code: EncodeCompanyDate(item.financial.report_date) for code, item in selected.items()
               if item.observed_at <= observed_at and (item.source_updated_at is None
                   or item.source_updated_at.date() == item.source_notice_at.date())}
    eligible = tuple(row[0] for row in formal.run(
        """SELECT f.code FROM json_each(?) requested CROSS JOIN company_facts f ON f.code=requested.key
           WHERE f.finance_state=? AND f.report_date>requested.value""",
        (json.dumps(periods), DATA_STATES[CompanyDataState.COMPLETE]),
    ))
    if daily_candidate:
        eligible += tuple(row[0] for row in formal.run(
            """SELECT f.code FROM json_each(?) requested CROSS JOIN company_facts f ON f.code=requested.key
               JOIN company_latest_financial l ON l.code=f.code
               WHERE f.finance_state=? AND l.report_date>requested.value AND f.report_date<>requested.value""",
            (json.dumps(periods), DATA_STATES[CompanyDataState.PARTIAL]),
        ) if selected[row[0]].source_updated_at is not None)
    if not eligible:
        return frozenset()
    parent = ReadCompanyPublicationIdentity(formal)
    if parent is None or parent.extraction_hash != extraction_hash or parent.published_at > observed_at:
        return frozenset()
    source_version = collected.run("PRAGMA data_version").require_one()[0]
    unused: set[str] = set()
    for offset in range(0, len(eligible), 128):
        _check_cancelled(cancel_requested)
        for fact in _confirmed_reports(collected, formal, eligible[offset:offset + 128], observed_at, parent,
                                       daily_candidate=daily_candidate):
            _check_cancelled(cancel_requested)
            item = selected[fact.code]
            period = item.financial.report_date
            if fact.latest_financial is None or not _can_retire_period(collected, fact, period, item.source_notice_at, observed_at):
                continue
            rows = collected.run(
                f"""SELECT d.source,d.source_key,d.title,d.published_at,({_STANDALONE}) FROM disclosure_codes c
                    JOIN disclosures d ON d.id=c.disclosure_id
                    WHERE c.code=? AND d.kind='announcement' AND d.published_at BETWEEN ? AND ? AND instr(d.title,'年')>0""",
                (fact.code, period.isoformat(), observed_at.isoformat()),
            )
            for source, key, title, stamp, standalone in rows:
                if not IsCompanyFinancialOriginal(title, period):
                    continue
                disclosed_at = datetime.fromisoformat(stamp)
                if (not standalone or CompanyFinancialOnlyReportPeriod(title) != period
                    or disclosed_at.date() != item.source_notice_at.date() or disclosed_at > fact.latest_financial.published_at
                    or fact.financial_state is CompanyDataState.PARTIAL and _has_checkpoint(collected, source, key)
                    or _has_document_use(collected, formal, source, key, fact.code)):
                    break
            else:
                unused.add(fact.code)
    _check_cancelled(cancel_requested)
    if (ReadCompanyPublicationIdentity(formal) != parent
        or collected.run("PRAGMA data_version").require_one()[0] != source_version):
        return frozenset()
    return frozenset(unused)


def ReadUnusedCompanyFinancialInputs(
    collected: SQLiteConnection,
    formal: SQLiteConnection,
    codes: Sequence[str],
    observed_at: datetime,
    extraction_hash: bytes,
    *,
    cancel_requested: Callable[[], bool] | None,
    daily_candidate: bool = False,
) -> frozenset[int]:
    """Use caller-pinned views; this decision neither completes nor deletes an input."""
    _check_cancelled(cancel_requested)
    parent = ReadCompanyPublicationIdentity(formal)
    if parent is None or parent.extraction_hash != extraction_hash or parent.published_at > observed_at:
        return frozenset()
    source_version = collected.run("PRAGMA data_version").require_one()[0]
    # Only a registered original can be retired. Avoid validating every
    # issuer's financial history when the queue contains unrelated notices.
    candidates: set[str] = set()
    rows = collected.run(
        """SELECT c.code,d.title FROM json_each(?) selected
           CROSS JOIN disclosure_codes c ON c.code=selected.value
           CROSS JOIN company_document_requirements q ON q.disclosure_id=c.disclosure_id
           CROSS JOIN disclosures d ON d.id=q.disclosure_id
           WHERE d.kind='announcement' AND d.published_at<=? AND instr(d.title,'年')>0""",
        (json.dumps(tuple(codes)), observed_at.isoformat()),
    )
    for code, title in rows:
        _check_cancelled(cancel_requested)
        if code not in candidates and CompanyFinancialOnlyReportPeriod(title) is not None:
            candidates.add(code)
    if not candidates:
        return frozenset()
    eligible = tuple(row[0] for row in formal.run(
        "SELECT f.code FROM json_each(?) supplied CROSS JOIN company_facts f ON f.code=supplied.value WHERE f.finance_state=?",
        (json.dumps(sorted(candidates)), DATA_STATES[CompanyDataState.COMPLETE]),
    ))
    if daily_candidate:
        eligible += tuple(row[0] for row in formal.run(
            "SELECT f.code FROM json_each(?) supplied CROSS JOIN company_facts f ON f.code=supplied.value WHERE f.finance_state=?",
            (json.dumps(sorted(candidates)), DATA_STATES[CompanyDataState.PARTIAL]),
        ))
    unused: set[int] = set()
    for offset in range(0, len(eligible), 128):
        _check_cancelled(cancel_requested)
        batch = eligible[offset:offset + 128]
        current = {fact.code: fact for fact in _confirmed_reports(collected, formal, batch, observed_at, parent,
                                                                  daily_candidate=daily_candidate)}
        if not current:
            continue
        slots = ",".join("?" for _ in current)
        rows = collected.run(
            "SELECT d.id,d.source,d.source_key,d.title,d.published_at,c.code FROM disclosures d "
            "JOIN company_document_requirements q ON q.disclosure_id=d.id "
            "JOIN disclosure_codes c ON c.disclosure_id=d.id "
            f"WHERE c.code IN ({slots}) AND d.kind='announcement' AND d.published_at<=? "
            f"AND {_STANDALONE}",
            (*current, observed_at.isoformat()),
        )
        for row in rows:
            _check_cancelled(cancel_requested)
            period = CompanyFinancialOnlyReportPeriod(row[3])
            if period is None or not _can_retire_period(collected, current[row[5]], period, datetime.fromisoformat(row[4]), observed_at):
                continue
            if current[row[5]].financial_state is CompanyDataState.PARTIAL and _has_checkpoint(collected, row[1], row[2]):
                continue
            if _has_document_use(collected, formal, row[1], row[2], row[5]):
                continue
            unused.add(row[0])
    _check_cancelled(cancel_requested)
    if (ReadCompanyPublicationIdentity(formal) != parent
        or collected.run("PRAGMA data_version").require_one()[0] != source_version):
        return frozenset()
    _check_cancelled(cancel_requested)
    return frozenset(unused)


def _has_revision(collected: SQLiteConnection, code: str, period: date, observed_at: datetime, *, unique_original: bool) -> bool:
    """Keep a prior original when a visible correction could refer to that period."""
    rows = collected.run(
        """SELECT d.title FROM disclosure_codes c JOIN disclosures d ON d.id=c.disclosure_id
           WHERE c.code=? AND d.kind='announcement' AND d.published_at BETWEEN ? AND ?""",
        (code, period.isoformat(), observed_at.isoformat()),
    )
    seen = False
    for (title,) in rows:
        periods = CompanyFinancialTitlePeriods(title)
        if periods and period not in periods:
            continue
        # A notice naming several reports cannot establish that an earlier
        # report is standalone, even when it is not a single-period correction.
        if len(periods) > 1 or IsCompanyFinancialDirectoryEvidence(title) and not IsCompanyFinancialOriginal(title, period):
            return True
        if unique_original and period in periods and CompanyDocumentNeedsReview(title):
            return True
        if unique_original and IsCompanyFinancialOriginal(title, period):
            if seen:
                return True
            seen = True
    return False


def _has_formal_use(formal: SQLiteConnection, source: str, source_key: str, code: str) -> bool:
    return any(
        formal.run(query, parameters).fetchone() is not None
        for query, parameters in (
            ("SELECT 1 FROM company_evidence_ref WHERE source=? AND source_key=? LIMIT 1",
             (EVIDENCE_SOURCES[source], source_key)),
            ("SELECT 1 FROM company_field_evidence WHERE source=? AND source_key=? LIMIT 1", (source, source_key)),
            ("SELECT 1 FROM company_input_receipt WHERE source=? AND source_key=? AND code=? LIMIT 1",
             (source, source_key, code)),
            ("SELECT 1 FROM company_exclusion WHERE source_key=? LIMIT 1", (source_key,)),
        )
    )


def _check_cancelled(cancel_requested: Callable[[], bool] | None) -> None:
    if cancel_requested is not None and cancel_requested():
        raise CompanySyncInterrupted("company_financial_input_use_cancelled")


__all__ = ["CompanyFinancialOnlyReportPeriod", "ReadUnusedCompanyFinancialInputs", "ReadUnusedCompanyFinancialTargets"]
