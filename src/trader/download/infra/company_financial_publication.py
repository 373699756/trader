"""Prepare exact issuer financial proof and read published material dependencies."""

from __future__ import annotations

import hashlib
import re
from collections import defaultdict
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

from trader.download.domain.company_evidence import CompanyFinancial, Disclosure, EvidenceMarket
from trader.download.domain.company_financial_admission import (
    CompanyFinancialAdmission,
    CompanyFinancialRevisionProof,
    CompanyQualifiedFinancialOriginal,
    ConfirmsCompanyFinancialOriginal,
    MatchCompanyFinancialOriginal,
)
from trader.download.domain.company_financial_report import (
    COMPANY_FINANCIAL_REPORT_DIGEST,
    COMPANY_FINANCIAL_REPORT_FIELDS,
    CompanyFinancialReportField,
    CompanyFinancialReportState,
    CompanyFinancialTitlePeriods,
    IsCompanyFinancialReportTitle,
)
from trader.download.domain.company_source_records import (
    CompanyFinancialField,
    CompanyFinancialSourceObservation,
    CompanyFinancialSourceValues,
)
from trader.download.infra.company_evidence_adoption import (
    CompanyFinancialEvidenceAdoption,
    ReadCompanyEvidenceAdoptionTime,
)
from trader.download.infra.company_fact_inputs import (
    DecodeCompanyDisclosure,
    ReadCompanyRevisionWindow,
    ReadRetainedCompanyDocument,
)
from trader.download.infra.company_facts_index import CompanyInputReceipt, ReadCompanyPublicationIdentity
from trader.download.infra.company_facts_protocol import EncodeCompanyTime, RequireCompanyTime
from trader.download.infra.company_financial_observations import ReadCompanyFinancialObservation
from trader.infra.serialization.canonical_codec import CanonicalDigest
from trader.infra.sqlite_connection import SQLiteConnection

_STATES: tuple[CompanyFinancialReportState, ...] = ("numeric", "not_applicable", "not_disclosed", "not_meaningful", "unquantified", "unsupported")
_SHANGHAI = ZoneInfo("Asia/Shanghai")
_ORIGINAL_REPORT = re.compile(r"[\u4e00-\u9fffA-Za-z0-9（）():：·*-]{0,80}20[0-9]{2}年[\u4e00-\u9fff]{1,4}报告(?:全文|正文)?")
_CORRECTION = re.compile(r"更正|修订|重述|差错|撤回|撤销|作废|勘误|补正|修正")
_POSSIBLE_CHANGE = re.compile(r"更新|调整|补充|取消")
_OTHER_SUBJECT = re.compile(r"说明会|业绩会|交流会|推介会|发布会|路演|预约披露|披露(?:日期|时间)|募集说明书|保荐书|转股价格")
# A shorthand or undated period is a possible contradiction only. It cannot
# establish a report identity or serve as positive confirmation.
_REVISION_PERIOD = re.compile(
    r"(?:(20\d\d)(?:年度?)?)?(第?[一1]季(?:度)?|半年度?|中期|中(?=报(?!告))|第?[三3]季(?:度)?|年度?)"
    r"报(?:告(?!书|摘要)|(?!告|表|酬|送|价|名))"
)
_FINANCIAL_STATEMENTS = re.compile(
    r"定期报告|财报|财务(?:会计)?(?:报告|报表|数据|信息)|会计差错|前期差错"
    r"|资产负债表|利润表|现金流量表|(?:股东|所有者)权益变动表"
)
_ISSUER_PROOF = "financial_issuer_original"
_DIGEST = re.compile(r"[0-9a-f]{64}")


def IsCompanyFinancialDirectoryEvidence(title: str, *, single_issuer: bool = True) -> bool:
    """Identify original and correction titles needed by financial admission."""
    normalized = "".join(title.split())
    period = _period(normalized) if single_issuer else None
    return (period is not None and IsCompanyFinancialOriginal(title, period)) or _is_financial_correction(normalized)


def IsCompanyFinancialOriginal(title: str, report_date: date) -> bool:
    """Select the full issuer report for one exact fiscal period."""
    normalized = "".join(title.split())
    return (_ORIGINAL_REPORT.fullmatch(normalized) is not None and IsCompanyFinancialReportTitle(normalized, report_date)
            and not _CORRECTION.search(normalized) and not _POSSIBLE_CHANGE.search(normalized)
            and not re.search(r"关于|说明|摘要|英文|境外|审议|审计|提示|意见|问询|回复|公告", normalized))


def IsCompanyFinancialCorrectionForPeriod(title: str, report_date: date) -> bool:
    """Match only a financial correction that names exactly the requested period."""
    normalized = "".join(title.split())
    return IsCompanyFinancialReportTitle(normalized, report_date) and _is_financial_correction(normalized)


def _is_financial_correction(title: str) -> bool:
    if not (_REVISION_PERIOD.search(title) or _FINANCIAL_STATEMENTS.search(title)):
        return False
    # A schedule change in a combined notice cannot negate an explicit correction.
    return _CORRECTION.search(title) is not None or (
        _POSSIBLE_CHANGE.search(title) is not None and _OTHER_SUBJECT.search(title) is None)


def _could_revise_report(title: str, report_date: date) -> bool:
    """A financial statement correction with no stated period can affect the current report."""
    title = "".join(title.split())
    if not _is_financial_correction(title):
        return False
    # "2026年半年度财务报表" and "2026年半年度报告" identify the same period.
    statement_title = _FINANCIAL_STATEMENTS.sub("报告", title)
    periods = _REVISION_PERIOD.findall(statement_title)
    if periods:
        months = {"一": 3, "1": 3, "半": 6, "中": 6, "三": 9, "3": 9, "年": 12}
        return any((not year or int(year) == report_date.year) and months[name.removeprefix("第")[0]] == report_date.month
                   for year, name in periods)
    years = re.findall(r"(?<!\d)(20\d\d)年(?:度)?(?:合并)?报告", statement_title)
    return not years or str(report_date.year) in years


def CompanyFinancialConfirmationCodes(collected: SQLiteConnection, cutoff: datetime) -> frozenset[str]:
    """Only retained issuer reports and confirmation notices can support a new admission."""
    rows = collected.run("""SELECT c.code,d.title FROM document_extractions x CROSS JOIN disclosures d ON d.id=x.disclosure_id
        JOIN disclosure_codes c ON c.disclosure_id=d.id
        WHERE d.kind='announcement' AND d.record_hash=x.record_hash AND d.body_checked=1 AND d.body_retained=1
        AND d.title LIKE '%年%报%告%'
        AND d.published_at>=? AND d.published_at<=?""",
        ((cutoff.date() - timedelta(days=365)).isoformat(), cutoff.isoformat()))
    return frozenset(code for code, title in rows if IsCompanyFinancialDirectoryEvidence(title))


def _conflicting_supplier_record(
    collected: SQLiteConnection, report: CompanyFinancial, record: str, cutoff: datetime,
) -> bool:
    return collected.run("""SELECT 1 FROM company_financial_observation
        WHERE code=? AND report_date=? AND record_hash<>? AND observed_at<=? LIMIT 1""",
        (report.code, report.report_date.isoformat(), record, cutoff.isoformat())).fetchone() is not None


def PrepareCompanyFinancialAdmissions(
    collected: SQLiteConnection,
    observations: tuple[CompanyFinancialSourceObservation, ...],
    cutoff: datetime,
    *,
    read_document: Callable[[bytes], str],
    check: Callable[[], None],
    revision_proofs: tuple[CompanyFinancialRevisionProof, ...] = (),
    observe_original: Callable[[CompanyQualifiedFinancialOriginal], None] | None = None,
    confirmation_codes: frozenset[str] | None = None,
) -> tuple[CompanyFinancialAdmission, ...]:
    """Reconcile a retained original with both the supplier and the issuer's revision history."""
    if cutoff.utcoffset() is None:
        raise ValueError("company_financial_admission_cutoff_invalid")
    cutoff = cutoff.astimezone(_SHANGHAI)
    proofs: dict[tuple[str, date, str], list[CompanyFinancialRevisionProof]] = {}
    for supplied in revision_proofs:
        if supplied.checked_through == cutoff:
            proofs.setdefault((supplied.original.codes[0], supplied.report_date, supplied.source_record_hash), []).append(supplied)
    candidates = CompanyFinancialConfirmationCodes(collected, cutoff) if confirmation_codes is None else confirmation_codes
    versions: dict[tuple[str, date], set[str]] = defaultdict(set)
    for item in observations:
        if item.observed_at <= cutoff:
            versions[item.business_key].add(item.record_hash)
    results = []
    for item in observations:
        check()
        report = item.financial
        matched = proofs.get((*item.business_key, item.record_hash), ())
        if len(matched) > 1 or item.observed_at > cutoff or not matched and report.code not in candidates:
            continue
        if len(versions[item.business_key]) != 1 or _conflicting_supplier_record(collected, report, item.record_hash, cutoff):
            continue
        proof = matched[0] if matched else None
        start = report.report_date + timedelta(days=1)
        rows = collected.run("""SELECT d.id,d.title
            FROM disclosure_codes c JOIN disclosures d ON d.id=c.disclosure_id
            WHERE c.code=? AND d.kind='announcement' AND d.published_at>=? AND d.published_at<=?""",
            (report.code, start.isoformat(), cutoff.isoformat()))
        original_id = correction_id = None
        for row in rows:
            check()
            title = "".join(row["title"].split())
            if any(period > report.report_date for period in CompanyFinancialTitlePeriods(title)):
                break
            if _could_revise_report(title, report.report_date):
                if (proof is not None or correction_id is not None or re.search(r"撤回|撤销|取消|作废", title)
                    or not IsCompanyFinancialCorrectionForPeriod(title, report.report_date)):
                    break
                correction_id = row["id"]
            if IsCompanyFinancialOriginal(title, report.report_date):
                if original_id is not None:
                    break
                original_id = row["id"]
        else:
            if original_id is None:
                continue
            if proof is None:
                ranges = ReadCompanyRevisionWindow(collected, EvidenceMarket(report.code), start, cutoff)
                if not ranges:
                    continue
                observation = ReadCompanyFinancialObservation(collected, report.code, report.report_date, item.record_hash)
                if observation is None or observation.observed_at > cutoff:
                    continue
            original = ReadRetainedCompanyDocument(collected, original_id, report.code, cutoff, read_document, check)
            if original is None:
                continue
            document, digest = original
            published = document.disclosure.published_at.astimezone(_SHANGHAI)
            if (proof is None and (document.disclosure.source != "cninfo"
                                    or not any(window.covers_disclosure(published) for window in ranges))
                or _DIGEST.fullmatch(document.disclosure.digest) is None
                or document.disclosure.source == "cninfo" and published.date() == cutoff.date()
                and published.time() == datetime.min.time()):
                continue
            if proof is None and correction_id is not None:
                confirmation = ReadRetainedCompanyDocument(collected, correction_id, report.code, cutoff, read_document, check)
                if confirmation is None or not ConfirmsCompanyFinancialOriginal(document, confirmation[0], report.report_date):
                    continue
                authority, body_hash = confirmation
                # CNINFO often provides a date at midnight. A same-day date cannot attest
                # that the correction was already available to this intraday cutoff.
                stamp = authority.disclosure.published_at.astimezone(_SHANGHAI)
                if (stamp.date() == cutoff.date() and stamp.time() == datetime.min.time()
                    or not any(window.covers_disclosure(stamp) for window in ranges)):
                    continue
                receipt = CanonicalDigest((document.disclosure, digest.hex(), authority.disclosure, body_hash.hex(),
                    item.record_hash, ranges))
                proof = CompanyFinancialRevisionProof(document.disclosure, report.report_date, start, cutoff,
                    item.record_hash, bytes.fromhex(receipt), authority.disclosure, body_hash)
            elif proof is None:
                receipt = CanonicalDigest((document.disclosure, digest.hex(), item.record_hash, ranges))
                proof = CompanyFinancialRevisionProof(document.disclosure, report.report_date, start, cutoff,
                    item.record_hash, bytes.fromhex(receipt))
            if proof is None or proof.original != document.disclosure:
                continue
            if observe_original is not None:
                observe_original(CompanyQualifiedFinancialOriginal(item, document, digest, proof))
            admitted = MatchCompanyFinancialOriginal(item, document, cutoff)
            if admitted is not None:
                results.append(CompanyFinancialAdmission(admitted, item, digest, proof))
    return tuple(results)


def _period(title: str) -> date | None:
    periods = CompanyFinancialTitlePeriods(title)
    return next(iter(periods)) if len(periods) == 1 else None


def CompanyFinancialAdmissionReceipts(
    proof: CompanyFinancialAdmission,
    *,
    extraction_hash: bytes,
    published_at: datetime,
) -> tuple[CompanyInputReceipt, ...]:
    """Bind the exact official body, supplier row and admitted values together."""
    original, supplier = proof.revision.original, proof.supplier
    fields = tuple(field for field, value in CompanyFinancialSourceValues(proof.report) if value is not None)
    policy = (f"{_ISSUER_PROOF}:{proof.report.report_date}:{supplier.record_hash}:"
              f"{_issuer_report_digest(proof.report, fields)}:{proof.revision.authority_evidence_hash.hex()}:{','.join(fields)}")
    receipts = (
        CompanyInputReceipt(original.source, original.identity, proof.report.code, original.digest,
            extraction_hash, proof.body_hash, published_at, "valid", _ISSUER_PROOF),
        CompanyInputReceipt(original.source, original.identity, proof.report.code, original.digest,
            hashlib.sha256(policy.encode()).digest(), proof.body_hash, published_at, "field_attempted", policy),
    )
    confirmation = proof.revision.confirmation
    if confirmation is None:
        return receipts
    policy = f"financial_revision_support:{proof.report.report_date}:{proof.revision.authority_evidence_hash.hex()}"
    return (*receipts,
        CompanyInputReceipt(confirmation.source, confirmation.identity, proof.report.code, confirmation.digest,
            extraction_hash, proof.revision.confirmation_body_hash, published_at, "valid", "financial_revision_support"),
        CompanyInputReceipt(confirmation.source, confirmation.identity, proof.report.code, confirmation.digest,
            hashlib.sha256(policy.encode()).digest(), proof.revision.confirmation_body_hash, published_at, "field_attempted", policy))


def _issuer_report_digest(report: CompanyFinancial, fields: tuple[CompanyFinancialField, ...]) -> str:
    values = tuple((field, None if value is None else 0.0 if value == 0 else float(value))
                   for field, value in CompanyFinancialSourceValues(report) if field in fields)
    return CanonicalDigest((report.code, report.report_date, EncodeCompanyTime(report.published_at), values))


def _issuer_policy_fields(part: str, report: CompanyFinancial) -> tuple[CompanyFinancialField, ...]:
    requested = part.split(",")
    fields = tuple(field for field, value in CompanyFinancialSourceValues(report) if field in requested and value is not None)
    return fields if ",".join(fields) == part else ()


@dataclass(frozen=True, slots=True)
class CompanyPublishedFinancialReference:
    report: CompanyFinancial
    fields: tuple[CompanyFinancialField, ...]
    supplier_digest: str
    revision_digest: str
    original_digest: str
    adopted_at: datetime


def ReadPublishedFinancialReferences(
    formal: SQLiteConnection, reports: Sequence[CompanyFinancial], cutoff: datetime, extraction_hash: bytes,
) -> tuple[CompanyPublishedFinancialReference, ...]:
    """Project only references matching the sealed value, without exporting receipts or reopening collection."""
    requested: dict[tuple[str, str], set[CompanyFinancial]] = defaultdict(set)
    for report in reports:
        requested[report.code, report.report_date.isoformat()].add(report)
    if not requested:
        return ()
    rows = formal.run("""
        SELECT r.code,r.source,r.source_key,r.record_hash,r.body_hash,r.policy_id,r.extraction_hash
        FROM company_input_receipt r JOIN company_input_receipt v
        ON v.code=r.code AND v.source=r.source AND v.source_key=r.source_key AND v.record_hash=r.record_hash
          AND v.body_hash=r.body_hash AND v.published_at<=r.published_at
        WHERE r.outcome='field_attempted' AND r.policy_id GLOB ? AND r.published_at<=?
          AND v.outcome='valid' AND v.extraction_hash=?
        ORDER BY r.code,r.policy_id,r.source,r.source_key,r.record_hash
        """, (_ISSUER_PROOF + ":*", EncodeCompanyTime(cutoff), extraction_hash))
    references: list[CompanyPublishedFinancialReference] = []
    for code, source, key, record, body, policy, signature in rows:
        parts = policy.split(":")
        if (len(parts) != 6 or signature != hashlib.sha256(policy.encode()).digest()
            or not all(_DIGEST.fullmatch(value) for value in parts[2:5]) or not isinstance(body, bytes) or len(body) != 32):
            continue
        for report in requested.get((code, parts[1]), ()):
            fields = _issuer_policy_fields(parts[5], report)
            if not fields or parts[3] != _issuer_report_digest(report, fields):
                continue
            evidence = CompanyFinancialEvidenceAdoption(code, source, key, record, body, policy)
            adopted = ReadCompanyEvidenceAdoptionTime(formal, evidence)
            if adopted is not None and report.published_at <= adopted <= cutoff:
                references.append(CompanyPublishedFinancialReference(
                    report, fields, parts[2], parts[4], body.hex(), adopted,
                ))
    return tuple(references)


@dataclass(frozen=True, slots=True)
class CompanyFinancialSourceProof:
    field: CompanyFinancialField
    value: float | None
    state: CompanyFinancialReportState
    source_keys: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class CompanyFinancialIssuerEvidence:
    supplier_report: CompanyFinancial
    source: str
    completed_fields: tuple[CompanyFinancialSourceProof, ...]


def CompanyAdmittedFinancialMaterials(formal: SQLiteConnection) -> tuple[tuple[str, str], ...]:
    rows = formal.run("""SELECT DISTINCT code,source_key FROM company_input_receipt WHERE outcome='field_attempted'
        AND (policy_id GLOB 'financial_issuer_original:*' OR policy_id GLOB 'financial_revision_support:*')""")
    return tuple((code, key) for code, key in rows)


def _revision_support(formal: SQLiteConnection, report: CompanyFinancial, authority: str, stamp: int) -> tuple[tuple[str, str, str, bytes], ...]:
    return tuple((source, key, record, body) for source, key, record, body in formal.run(
        """SELECT source,source_key,record_hash,body_hash FROM company_input_receipt
        WHERE code=? AND policy_id=? AND outcome='field_attempted' AND published_at<=?""",
        (report.code, f"financial_revision_support:{report.report_date}:{authority}", stamp)))


@dataclass(frozen=True, slots=True)
class _IssuerDirectory:
    originals: frozenset[tuple[str, str]]
    notices: frozenset[tuple[str, str]]


def _issuer_directory(collected: SQLiteConnection, report: CompanyFinancial, cutoff: datetime) -> _IssuerDirectory:
    start = report.report_date + timedelta(days=1)
    cutoff = cutoff.astimezone(_SHANGHAI)
    published_at = report.published_at.astimezone(_SHANGHAI).isoformat()
    rows = collected.run("""SELECT d.source,d.source_key,d.title,d.published_at,
        (SELECT COUNT(*) FROM disclosure_codes m WHERE m.disclosure_id=d.id) FROM disclosures d
        JOIN disclosure_codes c ON c.disclosure_id=d.id WHERE c.code=? AND d.kind='announcement'
        AND d.source IN ('cninfo','sse','szse','bse') AND d.published_at>=? AND d.published_at<=?""",
        (report.code, start.isoformat(), cutoff.isoformat()))
    originals = set()
    notices = set()
    for source, key, title, stamp, issuers in rows:
        # A date-only CNINFO entry cannot authorize a new value intraday.
        # It still disputes a previously admitted version until reconciled.
        if issuers == 1 and IsCompanyFinancialOriginal(title, report.report_date):
            originals.add((source, key))
        elif stamp >= published_at and _could_revise_report(title, report.report_date):
            notices.add((source, key))
    return _IssuerDirectory(frozenset(originals), frozenset(notices))


def ReadCompanyFinancialRevisionNotices(collected: SQLiteConnection, report: CompanyFinancial, cutoff: datetime) -> frozenset[tuple[str, str]]:
    """Include shared correction or withdrawal notices that may affect this issuer."""
    return _issuer_directory(collected, report, cutoff).notices


def _issuer_chain_changed(collected: SQLiteConnection, report: CompanyFinancial, cutoff: datetime,
    original: tuple[str, str, str, bytes], support: tuple[tuple[str, str, str, bytes], ...], directory: _IssuerDirectory,
) -> bool:
    if (directory.originals - {(original[0], original[1])}
        or len(support) > 1 or directory.notices.difference((source, key) for source, key, _, _ in support)):
        return True
    for source, key, record, body in (original, *support):
        current = collected.run("""SELECT d.record_hash,d.body_hash,
            (SELECT COUNT(*) FROM disclosure_codes c WHERE c.disclosure_id=d.id),
            EXISTS(SELECT 1 FROM disclosure_codes c WHERE c.disclosure_id=d.id AND c.code=?),
            EXISTS(SELECT 1 FROM document_supersessions x JOIN disclosures replacement ON replacement.id=x.replacement_id
                WHERE x.disclosure_id=d.id AND x.code=? AND x.record_hash=? AND replacement.record_hash=x.replacement_hash
                AND replacement.published_at<=?)
            FROM disclosures d WHERE d.source=? AND d.source_key=? AND d.published_at<=?""",
            (report.code, report.code, record, cutoff.isoformat(), source, key, cutoff.isoformat())).fetchone()
        # Ordinary expiry of archived material alone does not contradict its past receipt.
        if current is not None and (current[0] != record or current[1] is not None and current[1] != body
                                    or current[2] != 1 or not current[3] or current[4]):
            return True
    return False


@dataclass(frozen=True, slots=True)
class CompanyFinancialRevisionConflict:
    original_key: str
    confirmed_fields: frozenset[CompanyFinancialField]


def FindCompanyFinancialRevisionConflict(collected: SQLiteConnection, formal: SQLiteConnection, report: CompanyFinancial,
    cutoff: datetime,
) -> CompanyFinancialRevisionConflict | None:
    """Identify signed fields which lost their last current issuer version in this period."""
    prefix = f"{_ISSUER_PROOF}:{report.report_date}:"
    signed = formal.run("""SELECT source,source_key,record_hash,body_hash,published_at,policy_id FROM company_input_receipt
        WHERE code=? AND outcome='field_attempted' AND policy_id GLOB ? AND published_at<=? ORDER BY source,source_key,policy_id""",
        (report.code, prefix + "*", EncodeCompanyTime(cutoff))).fetchall()
    if not signed:
        return None
    directory = _issuer_directory(collected, report, cutoff)
    disputed: dict[CompanyFinancialField, str] = {}
    confirmed: set[CompanyFinancialField] = set()
    for source, key, record, body, stamp, policy in signed:
        parts = policy[len(prefix):].split(":")
        if len(parts) != 4:
            continue
        fields = _issuer_policy_fields(parts[3], report)
        if not fields or parts[1] != _issuer_report_digest(report, fields):
            continue
        support = _revision_support(formal, report, parts[2], stamp)
        if (_conflicting_supplier_record(collected, report, parts[0], cutoff)
            or _issuer_chain_changed(collected, report, cutoff, (source, key, record, body), support, directory)):
            disputed.update((field, key) for field in fields)
        else:
            confirmed.update(fields)
    original_key = next((key for field, key in disputed.items() if field not in confirmed), None)
    return CompanyFinancialRevisionConflict(original_key, frozenset(confirmed)) if original_key is not None else None


def CompanyFinancialAdmissionMatches(admission: CompanyFinancialAdmission, current: CompanyFinancial | None) -> bool:
    report = admission.report
    if current is None or (current.code, current.report_date, current.published_at) != (report.code, report.report_date, report.published_at):
        return False
    fields = tuple(field for field, value in CompanyFinancialSourceValues(report) if value is not None)
    return _issuer_report_digest(current, fields) == _issuer_report_digest(report, fields)


def CompanyFinancialAdmissionNeedsReceipts(formal: SQLiteConnection, admission: CompanyFinancialAdmission, extraction_hash: bytes) -> bool:
    """Require a fresh chain for a changed exact original or confirmation, even with identical numbers."""
    report = admission.report
    fields = tuple(field for field, value in CompanyFinancialSourceValues(report) if value is not None)
    digest = _issuer_report_digest(report, fields)
    original = admission.revision.original
    prefix = f"{_ISSUER_PROOF}:{report.report_date}:{admission.supplier.record_hash}:{digest}:"
    rows = formal.run("""SELECT r.policy_id,r.published_at FROM company_input_receipt r WHERE r.code=? AND r.source=?
        AND r.source_key=? AND r.record_hash=? AND r.body_hash=? AND r.outcome='field_attempted' AND r.policy_id GLOB ?
        AND EXISTS(SELECT 1 FROM company_input_receipt v WHERE v.code=r.code AND v.source=r.source AND v.source_key=r.source_key
            AND v.record_hash=r.record_hash AND v.body_hash=r.body_hash AND v.extraction_hash=? AND v.outcome='valid')""",
        (report.code, original.source, original.identity, original.digest, admission.body_hash, prefix + "*", extraction_hash))
    expected = admission.revision.confirmation
    for policy, stamp in rows:
        authority, _, names = policy[len(prefix):].partition(":")
        if names != ",".join(fields):
            continue
        support = _revision_support(formal, report, authority, stamp)
        # Extending a clean query window alone must not move an unchanged
        # original's first adoption time to the next synchronization.
        if expected is None and not support or expected is not None and support == (
            (expected.source, expected.identity, expected.digest, admission.revision.confirmation_body_hash),):
            return False
    return True


def ReadCompanyFinancialIssuerEvidence(
    collected: SQLiteConnection,
    formal: SQLiteConnection,
    report: CompanyFinancial,
    observed_at: datetime,
    extraction_hash: bytes,
) -> CompanyFinancialIssuerEvidence | None:
    """Trace an admitted report to its exact supplier row and issuer receipts."""
    if report.published_at > observed_at or FindCompanyFinancialRevisionConflict(collected, formal, report, observed_at) is not None:
        return None
    prefix = f"{_ISSUER_PROOF}:{report.report_date}:"
    directory = _issuer_directory(collected, report, observed_at)
    originals = collected.run("""
        SELECT d.source,d.source_key,d.record_hash,d.body_hash,d.title
        FROM disclosure_codes c JOIN disclosures d ON d.id=c.disclosure_id
        WHERE c.code=? AND d.published_at=? AND d.kind='announcement' AND d.body_checked=1
        AND NOT EXISTS(SELECT 1 FROM disclosure_codes other WHERE other.disclosure_id=d.id AND other.code<>c.code)
        AND EXISTS(SELECT 1 FROM document_extractions x WHERE x.disclosure_id=d.id AND x.record_hash=d.record_hash)
        """, (report.code, report.published_at.astimezone(_SHANGHAI).isoformat()))
    matched: dict[tuple[str, str, str, bytes], CompanyFinancialIssuerEvidence] = {}
    for source, key, record_hash, body, title in originals:
        if (not isinstance(body, bytes) or len(body) != 32
            or not IsCompanyFinancialOriginal(title, report.report_date)):
            continue
        candidates = formal.run("""
            SELECT r.published_at,r.policy_id,r.extraction_hash
            FROM company_input_receipt r JOIN company_input_receipt v
            ON v.source=r.source AND v.source_key=r.source_key AND v.code=r.code AND v.record_hash=r.record_hash
            AND v.body_hash=r.body_hash AND v.published_at<=r.published_at
            WHERE r.source=? AND r.source_key=? AND r.code=? AND r.record_hash=? AND r.body_hash=?
            AND r.outcome='field_attempted' AND r.policy_id GLOB ? AND r.published_at BETWEEN ? AND ?
            AND v.outcome='valid' AND v.extraction_hash=?
            """, (source, key, report.code, record_hash, body, prefix + "*", EncodeCompanyTime(report.published_at),
                   EncodeCompanyTime(observed_at), extraction_hash))
        for stamped, policy, digest in candidates:
            parts = policy[len(prefix):].split(":")
            if (len(parts) != 4 or not all(_DIGEST.fullmatch(value) for value in parts[:3])
                or digest != hashlib.sha256(policy.encode()).digest()):
                continue
            signed_fields = _issuer_policy_fields(parts[3], report)
            if not signed_fields or parts[1] != _issuer_report_digest(report, signed_fields):
                continue
            support = _revision_support(formal, report, parts[2], stamped)
            evidence = CompanyFinancialEvidenceAdoption(report.code, source, key, record_hash, body, policy)
            adopted = ReadCompanyEvidenceAdoptionTime(formal, evidence)
            if adopted is None or adopted > observed_at:
                continue
            if _issuer_chain_changed(collected, report, observed_at, (source, key, record_hash, body), support, directory):
                continue
            if support and (len(support) != 1 or collected.run("""SELECT 1 FROM disclosures d
                JOIN disclosure_codes c ON c.disclosure_id=d.id
                WHERE c.code=? AND d.source=? AND d.source_key=? AND d.record_hash=? AND d.body_hash=?
                AND d.body_checked=1 AND EXISTS(SELECT 1 FROM document_extractions x
                    WHERE x.disclosure_id=d.id AND x.record_hash=d.record_hash)""", (report.code, *support[0])).fetchone() is None):
                continue
            supplier = ReadCompanyFinancialObservation(collected, report.code, report.report_date, parts[0])
            if supplier is None or supplier.observed_at > RequireCompanyTime(stamped):
                continue
            keys = (key, support[0][1]) if support else (key,)
            fields = tuple(CompanyFinancialSourceProof(field, current, "numeric", keys)
                for (field, current), (_, supplied) in zip(CompanyFinancialSourceValues(report),
                    CompanyFinancialSourceValues(supplier.financial), strict=True)
                if field in signed_fields and supplied is None and current is not None)
            identity = (parts[0], source, key, body)
            previous = matched.get(identity)
            if previous is not None:
                fields = tuple(sorted(set(previous.completed_fields).union(fields), key=lambda item: item.field))
            matched[identity] = CompanyFinancialIssuerEvidence(supplier.financial, source, fields)
    return next(iter(matched.values())) if len(matched) == 1 else None


@dataclass(frozen=True, slots=True)
class _ReportSource:
    disclosure: Disclosure
    body_hash: bytes | None
    ready: bool

@dataclass(frozen=True, slots=True)
class CompanyFinancialMaterial:
    code: str
    source_key: str
    report_date: date

def ReadCompanyFinancialMaterials(formal: SQLiteConnection, codes: Sequence[str]) -> tuple[CompanyFinancialMaterial, ...]:
    if not codes:
        return ()
    slots = ",".join("?" for _ in codes)
    materials: list[CompanyFinancialMaterial] = []
    for row in formal.run(
        f"SELECT code,source_key,policy_id FROM company_input_receipt WHERE code IN ({slots}) "
        "AND outcome='field_attempted' AND (policy_id LIKE 'financial_source:%' OR policy_id LIKE 'financial_issuer_original:%' "
        "OR policy_id LIKE 'financial_revision_support:%')", codes,
    ):
        parts = row[2].split(":")
        if parts[0] == _ISSUER_PROOF:
            if len(parts) != 6 or any(_DIGEST.fullmatch(part) is None for part in parts[2:5]) or not parts[5]:
                raise ValueError("company_financial_source_policy_invalid")
        elif parts[0] == "financial_revision_support":
            if len(parts) != 3 or _DIGEST.fullmatch(parts[2]) is None:
                raise ValueError("company_financial_source_policy_invalid")
        elif len(parts) != 6 or parts[3] not in COMPANY_FINANCIAL_REPORT_FIELDS or parts[4] not in _STATES:
            raise ValueError("company_financial_source_policy_invalid")
        materials.append(CompanyFinancialMaterial(row[0], row[1], date.fromisoformat(parts[1])))
    return tuple(materials)

def CompanyFinancialReportValue(report: CompanyFinancial, field: CompanyFinancialReportField) -> float | None:
    if field == "basic_eps":
        return report.basic_eps
    if field == "roe_pct":
        return report.roe_pct
    if field == "core_profit_growth_pct":
        return report.core_profit_growth_pct
    return report.revenue_growth_pct

def _sources(collected: SQLiteConnection, report: CompanyFinancial, observed_at: datetime) -> tuple[_ReportSource, ...]:
    rows = collected.run(
        "SELECT d.*,c.code FROM disclosures d JOIN disclosure_codes c ON c.disclosure_id=d.id "
        "WHERE c.code=? AND d.kind='announcement' AND d.published_at>=? AND d.published_at<=? "
        "AND (d.title LIKE ? OR d.title LIKE ? OR d.title LIKE ?) "
        "AND (SELECT COUNT(*) FROM disclosure_codes m WHERE m.disclosure_id=d.id)=1 "
        "ORDER BY d.published_at DESC,d.source_key LIMIT 5",
        (report.code, (observed_at.date() - timedelta(days=365)).isoformat(), observed_at.isoformat(),
         f"%{report.report_date.year}%第三季度报告%", f"%{report.report_date.year}%三季度报告%",
         f"%{report.report_date.year}%三季报告%"),
    ).fetchall()
    sources: list[_ReportSource] = []
    for row in rows:
        if row["published_at"] != rows[0]["published_at"]:
            continue
        digest = row["body_hash"]
        if digest is not None and (not isinstance(digest, bytes) or len(digest) != 32):
            raise ValueError("company_financial_report_body_hash_invalid")
        sources.append(_ReportSource(DecodeCompanyDisclosure(row), digest, bool(row["body_checked"] and row["body_retained"])))
    return tuple(sources)

def _prefix(report: CompanyFinancial, sources: Sequence[_ReportSource], field: CompanyFinancialReportField) -> str:
    digest = CanonicalDigest((
        COMPANY_FINANCIAL_REPORT_DIGEST.hex(), report,
        tuple((source.disclosure, source.body_hash.hex() if source.body_hash is not None else None) for source in sources),
    ))
    return f"financial_source:{report.report_date}:{digest}:{field}:"

def _policy(prefix: str, state: CompanyFinancialReportState, value: float | None) -> str:
    normalized = 0.0 if value == 0 else value
    return prefix + state + ":" + CanonicalDigest((state, normalized))

def ReadCompanyFinancialSourceProofs(
    collected: SQLiteConnection,
    formal: SQLiteConnection,
    source_report: CompanyFinancial,
    published_report: CompanyFinancial | None,
    observed_at: datetime,
) -> tuple[CompanyFinancialSourceProof, ...]:
    """Reuse only exact current sources, original structured input and the sole published value."""
    if ((source_report.report_date.month, source_report.report_date.day) != (9, 30)
        or published_report is None
        or (published_report.code, published_report.report_date, published_report.published_at)
        != (source_report.code, source_report.report_date, source_report.published_at)):
        return ()
    sources = _sources(collected, source_report, observed_at)
    identity = ReadCompanyPublicationIdentity(formal)
    if (not sources or len(sources) > 4 or any(not source.ready or source.body_hash is None
        or source.disclosure.published_at != source_report.published_at for source in sources) or identity is None
        or any(formal.run(
            "SELECT 1 FROM company_input_receipt WHERE source=? AND source_key=? AND code=? AND record_hash=? "
            "AND body_hash=? AND extraction_hash=? AND outcome='valid'",
            (source.disclosure.source, source.disclosure.identity, source_report.code, source.disclosure.digest,
             source.body_hash, identity.extraction_hash),
        ).fetchone() is None for source in sources)):
        return ()
    proofs: list[CompanyFinancialSourceProof] = []
    for field in COMPANY_FINANCIAL_REPORT_FIELDS:
        if CompanyFinancialReportValue(source_report, field) is not None:
            continue
        value = CompanyFinancialReportValue(published_report, field)
        prefix = _prefix(source_report, sources, field)
        for state in _STATES:
            if (state == "numeric") != (value is not None):
                continue
            policy = _policy(prefix, state, value)
            if all(formal.run(
                "SELECT 1 FROM company_input_receipt WHERE source=? AND source_key=? AND code=? AND record_hash=? "
                "AND body_hash=? AND extraction_hash=? AND outcome='field_attempted' AND policy_id=?",
                (source.disclosure.source, source.disclosure.identity, source_report.code, source.disclosure.digest,
                 source.body_hash, hashlib.sha256(policy.encode()).digest(), policy),
            ).fetchone() is not None for source in sources):
                proofs.append(CompanyFinancialSourceProof(field, value, state, tuple(source.disclosure.identity for source in sources)))
                break
    return tuple(proofs)

__all__ = [
    "CompanyPublishedFinancialReference", "ReadPublishedFinancialReferences",
    "CompanyAdmittedFinancialMaterials", "CompanyFinancialAdmissionMatches", "CompanyFinancialAdmissionNeedsReceipts",
    "CompanyFinancialAdmissionReceipts", "CompanyFinancialConfirmationCodes", "CompanyFinancialIssuerEvidence",
    "CompanyFinancialMaterial", "CompanyFinancialReportValue", "CompanyFinancialRevisionConflict",
    "CompanyFinancialSourceProof", "FindCompanyFinancialRevisionConflict",
    "IsCompanyFinancialCorrectionForPeriod", "IsCompanyFinancialDirectoryEvidence", "IsCompanyFinancialOriginal",
    "PrepareCompanyFinancialAdmissions", "ReadCompanyFinancialIssuerEvidence", "ReadCompanyFinancialMaterials",
    "ReadCompanyFinancialRevisionNotices", "ReadCompanyFinancialSourceProofs",
]
