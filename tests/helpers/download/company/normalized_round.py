"""Sealed company baseline, normalized database and paginated financial inputs."""

from __future__ import annotations

from collections.abc import Callable
from datetime import date, datetime, timedelta
from pathlib import Path

from tests.helpers.download.configuration import CompanyEventPolicyFixture
from tests.helpers.download.company import company_evidence as fixtures
from tests.helpers.download.company.company_annual_income import PublishAnnualContract
from tests.helpers.download.company_resources import SQLiteCompanyFactsIndexFixture
from tests.helpers.shared.configuration import SQLitePolicyFixture
from trader.download.domain.company_evidence import CompanyFinancial, DisclosurePage, DisclosurePartition
from trader.download.domain.company_source_records import (
    CompanyFinancialMissingField,
    CompanyFinancialSourceObservation,
    CompanyFinancialSourcePage,
    CompanyFinancialSourceRecordHash,
    CompanyFinancialSourceValues,
)
from trader.download.infra.company_fact_rows import ReadCompanyFactRows
from trader.download.infra.company_field_publication import CompanyFieldProofRulesHash, PrepareCompanyFieldResults
from trader.download.infra.company_facts_index import CompanyInputReceipt, ReadCompanyPublicationIdentity
from trader.download.infra.company_facts_protocol import DecodeCompanyLabel, EVIDENCE_SOURCES, RequireCompanyTime
from trader.download.infra.company_normalized_index import CompanyNormalizationBaseline, SQLiteCompanyNormalizedIndex
from trader.infra.sqlite_connection import SQLiteSession


FINANCIAL_CUTOFF = fixtures.NOW + timedelta(days=31)
NOTICE_TIME = fixtures.NOW + timedelta(days=14)
BASELINE_CODES = ("600001",)


def BuildNormalizationBaseline(tmp_path: Path) -> CompanyNormalizationBaseline:
    legacy = fixtures.BuildCompanyEvidence(tmp_path / "baseline")
    PublishAnnualContract(legacy)
    risk = fixtures.DisclosureFixture("known-risk", "关于收到中国证监会立案告知书的公告")
    legacy.commit_page(DisclosurePartition("sse", fixtures.NOW.date(), fixtures.NOW.date()), DisclosurePage((risk,), 1, False), fixtures.NOW)
    legacy.commit_document(risk, fixtures.DocumentExtraction("本公司收到中国证监会立案告知书，公司涉嫌信息披露违法违规。"), fixtures.NOW)
    legacy.publish(BASELINE_CODES, fixtures.NOW)
    with SQLiteSession(legacy.path) as raw, SQLiteSession(legacy.facts_path) as formal:
        identity = ReadCompanyPublicationIdentity(formal)
        assert identity is not None
        facts = ReadCompanyFactRows(formal, BASELINE_CODES)
        fields = tuple(field for fact in facts for field in PrepareCompanyFieldResults(
            raw, formal, fact, (), observed_at=fixtures.NOW, extraction_hash=identity.extraction_hash,
            event_policy=CompanyEventPolicyFixture(), read_document=legacy._documents.read, revalidate=True,
        ).results)
        receipts = tuple(CompanyInputReceipt(row[0], row[1], row[2], row[3], row[4], row[5], RequireCompanyTime(row[6]), row[7], row[8])
                         for row in formal.run("SELECT * FROM company_input_receipt ORDER BY source,source_key,code,record_hash,extraction_hash"))
        sources = tuple((row[0], DecodeCompanyLabel(EVIDENCE_SOURCES, row[1])) for row in formal.run("SELECT source_key,source FROM company_evidence_ref ORDER BY source_key"))
    return CompanyNormalizationBaseline(facts, fields, receipts, sources, identity, CompanyFieldProofRulesHash())


def BuildNormalizedIndex(
    tmp_path: Path,
    baseline: CompanyNormalizationBaseline | None = None,
    clean: Callable[[], None] | None = None,
) -> tuple[SQLiteCompanyNormalizedIndex, SQLiteCompanyFactsIndexFixture]:
    facts = SQLiteCompanyFactsIndexFixture(tmp_path / "formal.sqlite3")
    index = SQLiteCompanyNormalizedIndex(
        tmp_path / "normalized.sqlite3", facts, event_policy=CompanyEventPolicyFixture(),
        sqlite_policy=SQLitePolicyFixture(), clean_material=clean or (lambda: None),
    )
    index.initialize()
    if baseline is not None:
        index.seed(baseline)
    return index, facts


def FinancialObservation(
    *,
    code: str = "600001",
    at: datetime = NOTICE_TIME,
    cutoff: datetime = FINANCIAL_CUTOFF,
    period: date = date(2026, 9, 30),
    eps: float | None = 2.0,
    parent: float | None = 100.0,
    update_delay: timedelta | None = timedelta(0),
) -> CompanyFinancialSourceObservation:
    financial = CompanyFinancial(code, period, at, eps, 5, 1, 3, 4, 5, parent, 90)
    source_key = code + ".SH"
    updated = at + update_delay if update_delay is not None else None
    return CompanyFinancialSourceObservation(
        financial, source_key, at, updated, cutoff, "CNY",
        CompanyFinancialSourceRecordHash(financial, source_key, at, updated, "CNY"),
        tuple(CompanyFinancialMissingField(field) for field, value in CompanyFinancialSourceValues(financial) if value is None),
    )


def FinancialPage(
    *observations: CompanyFinancialSourceObservation, page: int = 1, pages: int = 1, total: int | None = None
) -> CompanyFinancialSourcePage:
    return CompanyFinancialSourcePage(page, pages, len(observations) if total is None else total, len(observations), tuple(observations), "a" * 64)
