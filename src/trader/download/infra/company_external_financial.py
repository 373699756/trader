"""Adopt explicitly reviewed issuer cells from a sealed external directory and the matching closed supplier round."""

from __future__ import annotations

import csv
import hashlib
import json
import re
from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import date, datetime, timedelta
from decimal import ROUND_HALF_UP, Decimal
from pathlib import Path
from zoneinfo import ZoneInfo

from trader.download.application.company_financial_producer import ResolveCompanyFinancialScoringQuery
from trader.download.domain.company_events import CompanyEventPolicy
from trader.download.domain.company_evidence import CompanyFinancial, EvidenceMarket
from trader.download.domain.company_facts import CompanyFacts
from trader.download.domain.company_financial_admission import (
    CompanyFinancialAdmission,
    CompanyFinancialRevisionProof,
    CompanyQualifiedFinancialOriginal,
)
from trader.download.domain.company_financial_report import CompanyFinancialTitlePeriods
from trader.download.domain.company_normalization import ApplyCompanyFinancialAdmission
from trader.download.domain.company_source_records import CompanyFinancialSourceObservation
from trader.download.domain.company_supplement import CompanySupplementBlockers
from trader.download.domain.company_sync import CompanySyncFamily, CompanySyncRoundIdentity
from trader.download.infra.company_document_link_rows import ReadCompanyDocumentLinks
from trader.download.infra.company_fact_inputs import DecodeCompanyDisclosure, ReadCompanyRevisionWindow
from trader.download.infra.company_fact_rows import ReadCompanyFactRows
from trader.download.infra.company_facts_index import CompanyPublicationIdentity, ReadCompanyPublicationIdentity
from trader.download.infra.company_facts_protocol import CompanyExtractionHash
from trader.download.infra.company_facts_schema import COMPANY_FACTS_SCHEMA
from trader.download.infra.company_field_publication import CompanyFieldProofRulesHash
from trader.download.infra.company_field_result_rows import ReadCompanyFactsWithFieldResults
from trader.download.infra.company_financial_observations import ReadCompanyFinancialObservations
from trader.download.infra.company_financial_publication import (
    CompanyFinancialAdmissionMatches,
    IsCompanyFinancialDirectoryEvidence,
    PrepareCompanyFinancialAdmissions,
    ReadCompanyFinancialIssuerEvidence,
)
from trader.download.infra.company_normalized_index import (
    ReadClosedCompanyFinancialObservations,
    SQLiteCompanyNormalizedIndex,
)
from trader.download.infra.company_source_schema import COMPANY_SOURCE_SCHEMA
from trader.download.infra.company_supplement import CommitCompanyFinancialSupplements
from trader.download.infra.company_sync_journal import COMPANY_SYNC_JOURNAL_SCHEMA, ReadCompanySyncActivePlan
from trader.infra.process_lock import ProcessLock
from trader.infra.regular_file import ReadRegularFile
from trader.infra.serialization.canonical_codec import CanonicalDigest
from trader.infra.settings.data_paths import DataPaths
from trader.infra.sqlite_connection import (
    EnsureSQLiteSchema,
    SQLiteConnection,
    SQLiteConnectionOptions,
    SQLiteSession,
    SQLiteTransaction,
)
from trader.infra.sqlite_policy import SQLiteIoPolicy
from trader.infra.sqlite_publication import VerifySQLiteFile

_SHANGHAI = ZoneInfo("Asia/Shanghai")
_READ_ONLY = SQLiteConnectionOptions(read_only=True, query_only=True)


@dataclass(frozen=True, slots=True)
class ExternalFinancialResult:
    publication: CompanyPublicationIdentity
    admitted: tuple[str, ...]
    rejected: tuple[tuple[str, str], ...]


@dataclass(frozen=True, slots=True)
class _RevenueCell:
    code: str
    identity: str
    report_date: date
    page: int
    line: int
    raw: str
    header_lines: int


def _reviewed_cells(path: Path) -> tuple[_RevenueCell, ...]:
    data = ReadRegularFile(path, maximum_bytes=256 * 1024)
    rows = csv.reader(data.decode("utf-8").splitlines(), strict=True)
    if next(rows, []) != ["code", "identity", "report_date", "page", "line", "raw", "header_lines"]:
        raise ValueError("company_external_review_header_invalid")
    cells = tuple(_RevenueCell(code, identity, date.fromisoformat(period), int(page), int(line), raw, int(height))
                  for code, identity, period, page, line, raw, height in rows)
    if (not cells or len(cells) > 512 or len({item.code for item in cells}) != len(cells)
        or len({item.identity for item in cells}) != len(cells)
        or any(not re.fullmatch("[0-9]{6}", item.code) or not re.fullmatch("[0-9]{1,20}", item.identity)
               or item.report_date.month != 9 or item.report_date.day != 30 or item.page != 1
               or item.header_lines not in (3, 5) or not item.header_lines < item.line <= 200
               or not re.fullmatch(r"-?[0-9]{1,12}\.[0-9]{2}%?", item.raw) for item in cells)):
        raise ValueError("company_external_review_invalid")
    return tuple(sorted(cells, key=lambda item: item.code))


def _verify_cell(cell: _RevenueCell, text: str, supplier_value: float) -> bool:
    """Check only the external reviewer's exact page, row and YTD column. Never search for another match."""
    lines = text.split("\n", 200)
    index = cell.line - 1
    if index >= len(lines) or "\f" in "".join(lines[:index + 1]):
        return False
    row = re.split(r"(?:[ ]{2,}|\t)+", lines[index].strip())
    if len(row) != 5 or row[0] not in ("营业收入（元）", "营业收入") or row[4] != cell.raw:
        return False
    headers = lines[index - cell.header_lines:index]
    last = tuple(line.split()[-1] if line.split() else "" for line in headers)
    if cell.header_lines == 3:
        if (not cell.raw.endswith("%") or last[1] not in ("年初至报告期末", "本报告期")
            or last[0] + last[2] != "年初至报告期末比上年同期增减"):
            return False
    elif last != ("年初至报告期", "末比上年同期", "年初至报告期末", "增减变动幅度", "(%)"):
        return False
    stated = Decimal(cell.raw.removesuffix("%"))
    supplied = Decimal(str(supplier_value))
    return abs(supplied - stated) < Decimal(".01") and supplied.quantize(Decimal(".01"), rounding=ROUND_HALF_UP) == stated


@dataclass(frozen=True, slots=True)
class _Window:
    digest: str
    challenged: frozenset[str]


def _review_directory(
    evidence: SQLiteConnection, directory: Path, market: str, start: date, cutoff: datetime,
    check: Callable[[], None],
) -> _Window:
    """Bridge the last closed day inclusively, using full daily market directories, never a targeted code query."""
    days = (cutoff.date() - start).days
    if not 0 <= days <= 31 or market not in ("sse", "szse"):
        raise ValueError("company_external_window_invalid")
    digests = []
    challenged: set[str] = set()
    for offset in range(days + 1):
        check()
        day = (start + timedelta(days=offset)).isoformat()
        key = f"latest-{market}-{day}"
        row = evidence.run("""SELECT record_count,digest FROM official_window
            WHERE batch=? AND queried_at=? AND first_day=? AND last_day=? AND scope=?""",
            (key, cutoff.isoformat(), day, day, market)).require_one()
        raw = ReadRegularFile(directory / (key + ".json"), maximum_bytes=4 * 1024 * 1024)
        if hashlib.sha256(raw).hexdigest() != row[1]:
            raise ValueError("company_external_window_digest_invalid")
        data = json.loads(raw)
        if (not isinstance(data, dict) or not isinstance(data.get("disclosures"), list)
            or datetime.fromisoformat(data["at"]) != cutoff or not 0 <= row[0] <= 3000
            or len(data["disclosures"]) != row[0]):
            raise ValueError("company_external_window_incomplete")
        seen: set[str] = set()
        for item in data["disclosures"]:
            when = datetime.fromisoformat(item["published_at"])
            codes = item["codes"]
            title = item["title"]
            if (item["source"] != "cninfo" or item["kind"] != "announcement" or not title
                or not re.fullmatch("[0-9]{1,20}", item["identity"]) or item["identity"] in seen
                or not re.fullmatch("[0-9a-f]{64}", item["digest"]) or when.utcoffset() is None
                or when > cutoff or when.astimezone(_SHANGHAI).date().isoformat() != day
                or not isinstance(codes, list) or not codes or any(EvidenceMarket(code) != market for code in codes)):
                raise ValueError("company_external_window_member_invalid")
            seen.add(item["identity"])
            if IsCompanyFinancialDirectoryEvidence(title) or CompanyFinancialTitlePeriods("".join(title.split())):
                challenged.update(codes)
        digests.append((key, row[0], row[1]))
    return _Window(CanonicalDigest((cutoff, tuple(digests))), frozenset(challenged))


def _authority(
    source: SQLiteConnection, evidence: SQLiteConnection, claim: _RevenueCell, supplier: CompanyFinancialSourceObservation,
    window: _Window, previous_cutoff: datetime, cutoff: datetime, observed_at: datetime,
) -> CompanyFinancialRevisionProof | None:
    start = claim.report_date + timedelta(days=1)
    ranges = ReadCompanyRevisionWindow(source, EvidenceMarket(claim.code), start, previous_cutoff)
    if not ranges or claim.code in window.challenged:
        return None
    row = evidence.run("""SELECT d.title,d.published_at,d.url,d.record_hash,d.observed_at,
            p.downloaded_at,p.pdf_sha256,p.pdf,l.verified_link_at
        FROM financial_report_link l JOIN official_disclosure d USING(code,identity)
        JOIN official_document p ON p.identity=d.identity AND p.url=d.url AND p.published_at=d.published_at
        JOIN financial_source_row r USING(code)
        WHERE l.code=? AND l.identity=? AND l.report_date=? AND l.classification='quarterly'
          AND l.prior_identity IS NULL AND l.alert_identity IS NULL AND length(p.pdf) BETWEEN 1 AND 8388608
          AND r.scope='market' AND r.status='supplier_observation' AND r.record_hash=?
          AND NOT EXISTS(SELECT 1 FROM official_financial_revision v WHERE v.code=l.code AND v.report_date=l.report_date)
          AND NOT EXISTS(SELECT 1 FROM official_financial_field f WHERE f.code=l.code AND f.report_date=l.report_date
                         AND f.field='revenue_growth_pct')""",
        (claim.code, claim.identity, claim.report_date.isoformat(), supplier.record_hash)).fetchone()
    if (row is None or not isinstance(row[7], bytes) or not row[7].startswith(b"%PDF-")
        or hashlib.sha256(row[7]).hexdigest() != row[6]):
        return None
    match = source.run("""SELECT d.*,c.code FROM disclosures d JOIN disclosure_codes c ON c.disclosure_id=d.id
        JOIN document_extractions x ON x.disclosure_id=d.id AND x.record_hash=d.record_hash
        WHERE c.code=? AND d.source='cninfo' AND d.source_key=? AND d.kind='announcement'
          AND d.title=? AND d.published_at=? AND d.url=? AND d.record_hash=? AND x.payload_hash=?""",
        (claim.code, claim.identity, *row[:4], bytes.fromhex(row[6]))).fetchone()
    if match is None:
        return None
    issuer = DecodeCompanyDisclosure(match)
    evidence_times = tuple(datetime.fromisoformat(row[index]) for index in (4, 5, 8))
    if (not all(issuer.published_at <= stamp <= observed_at for stamp in evidence_times)
        or not any(span.covers_disclosure(issuer.published_at) for span in ranges)
        or supplier.source_updated_at is None or supplier.source_updated_at.date() != issuer.published_at.date()
        or supplier.source_notice_at.date() != issuer.published_at.date()):
        return None
    receipt = CanonicalDigest((issuer, match["body_hash"].hex(), row[6], claim, evidence_times,
                               supplier.record_hash, supplier.observed_at, ranges, window.digest))
    return CompanyFinancialRevisionProof(issuer, claim.report_date, start, cutoff, supplier.record_hash, bytes.fromhex(receipt))



def _admit(
    claim: _RevenueCell, fact: CompanyFacts, supplier: CompanyFinancialSourceObservation,
    source: SQLiteConnection, formal: SQLiteConnection, evidence: SQLiteConnection, window: _Window,
    previous_cutoff: datetime, cutoff: datetime, observed_at: datetime, extraction_hash: bytes,
    read_document: Callable[[bytes], str], check: Callable[[], None],
) -> CompanyFinancialAdmission | str:
    report = fact.latest_financial
    if (report is None or report.report_date != claim.report_date or report.revenue_growth_pct is not None
        or fact.published_at > cutoff or supplier.business_key != (claim.code, claim.report_date)):
        return "outside_missing_period"
    supplied = supplier.financial.revenue_growth_pct
    if supplied is None or not previous_cutoff <= supplier.observed_at <= cutoff:
        return "supplier_unverified"
    original = ReadCompanyFinancialIssuerEvidence(source, formal, report, observed_at, extraction_hash)
    if original is None or original.supplier_report != supplier.financial or original.source != "cninfo":
        return "issuer_chain_unverified"
    revision = _authority(source, evidence, claim, supplier, window, previous_cutoff, cutoff, observed_at)
    if revision is None or revision.original.published_at != report.published_at:
        return "revision_unverified"
    verified: list[CompanyQualifiedFinancialOriginal] = []
    PrepareCompanyFinancialAdmissions(
        source, (supplier,), cutoff, read_document=read_document, check=check, revision_proofs=(revision,),
        observe_original=verified.append, confirmation_codes=frozenset(),
    )
    if len(verified) != 1 or CompanySupplementBlockers(verified[0], ("revenue_growth_pct",)):
        return "original_unverified"
    if not _verify_cell(claim, verified[0].document.text, supplied):
        return "cell_unverified"
    # A review cannot import unrelated supplier values, ratios derived from two filings or risk-only claims.
    confirmed = CompanyFinancial(claim.code, claim.report_date, report.published_at,
                                 None, None, supplied, None, None, None, None, None)
    return CompanyFinancialAdmission(confirmed, supplier, verified[0].body_hash, revision)


def PublishExternalCompanyFinancials(
    *, paths: DataPaths, event_policy: CompanyEventPolicy, sqlite_policy: SQLiteIoPolicy,
    publisher: SQLiteCompanyNormalizedIndex, read_document: Callable[[bytes], str], cutoff: datetime,
    now: Callable[[], datetime], check: Callable[[], None], evidence: Path, directory: Path, cells: Path,
    expected_publication: bytes,
) -> ExternalFinancialResult:
    """Acquire the ordinary writer lock and seal only explicitly reviewed cells against the named parent."""
    if (publisher.path.resolve() != paths.company_sources.resolve()
        or publisher.formal_path.resolve() != paths.company.resolve()):
        raise ValueError("company_external_publisher_mismatch")
    claims = _reviewed_cells(cells)
    codes = tuple(item.code for item in claims)
    rules = CompanyFieldProofRulesHash()
    prepared: list[CompanyFacts] = []
    proofs: list[CompanyFinancialAdmission] = []
    rejected: list[tuple[str, str]] = []
    with (ProcessLock(paths.company_raw / "evidence.lock", label="manual issuer review"),
          SQLiteSession(paths.company_sync, _READ_ONLY, sqlite_policy=sqlite_policy) as journal,
          SQLiteSession(paths.company_sources, _READ_ONLY, sqlite_policy=sqlite_policy) as source,
          SQLiteSession(paths.company, _READ_ONLY, sqlite_policy=sqlite_policy) as formal,
          SQLiteSession(evidence, _READ_ONLY, sqlite_policy=sqlite_policy) as external):
        observed_at = now()
        if cutoff.utcoffset() is None or observed_at.utcoffset() is None:
            raise ValueError("company_external_cutoff_invalid")
        observed_at = observed_at.astimezone(_SHANGHAI)
        cutoff = cutoff.astimezone(_SHANGHAI)
        if cutoff > observed_at or cutoff.date() != observed_at.date():
            raise ValueError("company_external_cutoff_invalid")
        VerifySQLiteFile(paths.company, sqlite_policy=sqlite_policy, check=check, file_only=True)
        with SQLiteTransaction(journal), SQLiteTransaction(source), SQLiteTransaction(formal), SQLiteTransaction(external):
            EnsureSQLiteSchema(journal, COMPANY_SYNC_JOURNAL_SCHEMA, exact=True)
            EnsureSQLiteSchema(source, COMPANY_SOURCE_SCHEMA, exact=True)
            EnsureSQLiteSchema(formal, COMPANY_FACTS_SCHEMA, exact=True)
            expected = ReadCompanyPublicationIdentity(formal)
            if (expected is None or expected.content_hash != expected_publication or expected.published_at > observed_at
                or expected.extraction_hash != CompanyExtractionHash(event_policy) or publisher.has_pending_publication()):
                raise ValueError("company_external_parent_changed")
            active = ReadCompanySyncActivePlan(journal)
            if active is None:
                raise ValueError("company_external_scope_missing")
            round_id, scope, plans, _ = active
            if (round_id != CompanySyncRoundIdentity(scope, plans) or CompanySyncFamily.FINANCIAL not in scope.families
                or not set(codes).issubset(scope.codes) or scope.cutoff > cutoff):
                raise ValueError("company_external_scope_invalid")
            financial = next(plan for plan in plans if plan.family is CompanySyncFamily.FINANCIAL)
            query = ResolveCompanyFinancialScoringQuery(scope.cutoff, financial)
            closed = ReadClosedCompanyFinancialObservations(source, query, scope.codes, scope.cutoff)
            known = {item.financial.code: item for item in closed}
            fresh = ReadCompanyFinancialObservations(external, codes)
            if tuple(item.financial.code for item in fresh) != codes:
                raise ValueError("company_external_supplier_ambiguous")
            windows = {market: _review_directory(external, directory, market, scope.cutoff.date(), cutoff, check)
                       for market in sorted({EvidenceMarket(code) for code in codes})}
            previous = ReadCompanyFactRows(formal, codes)
            if tuple(fact.code for fact in previous) != codes:
                raise ValueError("company_external_population_incomplete")
            for claim, fact, supplier in zip(claims, previous, fresh, strict=True):
                check()
                old = known.get(claim.code)
                if old is None or old.record_hash != supplier.record_hash:
                    rejected.append((claim.code, "closed_supplier_changed"))
                    continue
                proof = _admit(claim, fact, supplier, source, formal, external, windows[EvidenceMarket(claim.code)],
                               scope.cutoff, cutoff, observed_at, expected.extraction_hash, read_document, check)
                if isinstance(proof, str):
                    rejected.append((claim.code, proof))
                    continue
                updated = ApplyCompanyFinancialAdmission(fact, proof, cutoff)
                if not CompanyFinancialAdmissionMatches(proof, updated.latest_financial):
                    rejected.append((claim.code, "existing_value_conflict"))
                    continue
                prepared.append(updated)
                proofs.append(proof)
            admitted = tuple(item.code for item in prepared)
            if not admitted:
                return ExternalFinancialResult(expected, (), tuple(rejected))
            _, fields = ReadCompanyFactsWithFieldResults(formal, admitted)
            links = ReadCompanyDocumentLinks(formal, admitted)
        adopted_at = now()
        if adopted_at.utcoffset() is None or adopted_at < observed_at or adopted_at.astimezone(_SHANGHAI).date() != cutoff.date():
            raise ValueError("company_external_cutoff_invalid")
        adopted_at = adopted_at.astimezone(_SHANGHAI)
        committed = CommitCompanyFinancialSupplements(
            publisher, paths, sqlite_policy, formal, expected, rules,
            [replace(item, published_at=adopted_at) for item in prepared], proofs, fields, links, adopted_at, check,
        )
        return ExternalFinancialResult(committed, admitted, tuple(rejected))


__all__ = ["ExternalFinancialResult", "PublishExternalCompanyFinancials"]
