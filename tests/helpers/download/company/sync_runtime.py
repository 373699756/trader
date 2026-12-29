"""Real company databases and request accounting with isolated, deterministic suppliers."""

from __future__ import annotations

from collections.abc import Callable
from datetime import date, datetime
from pathlib import Path
from typing import Literal, NoReturn

from tests.helpers.download.configuration import CompanyEventPolicyFixture
from tests.helpers.shared.configuration import SQLitePolicyFixture
from trader.download.domain.company_annual_income import CompanyAnnualIncomeRequest
from trader.download.domain.company_evidence import (
    Disclosure,
    DisclosurePage,
    DisclosurePartition,
    DisclosureSecurity,
    DocumentRoute,
    StructuredCompanyPage,
    StructuredCompanyQuery,
)
from trader.download.domain.company_financial_admission import CompanyFinancialRevisionProof
from trader.download.domain.company_financial_report import CompanyFinancialReportRequest
from trader.download.domain.company_source_records import CompanyFinancialSourcePage
from trader.download.domain.company_sync import CompanySyncRoundScope
from trader.download.infra.company_document_files import CompanyDocumentFiles
from trader.download.infra.company_facts_index import SQLiteCompanyFactsIndex
from trader.download.infra.company_facts_reader import SQLiteCompanyEvidenceReader
from trader.download.infra.company_material_index import SQLiteCompanyMaterialIndex
from trader.download.infra.company_normalized_index import SQLiteCompanyNormalizedIndex
from trader.download.infra.company_sync_inputs import SQLiteCompanySyncInputs
from trader.download.infra.company_sync_journal import SQLiteCompanySyncRoundJournal
from trader.download.infra.company_sync_runtime import (
    CompanySyncDatabases,
    CompanySyncObservers,
    CompanySyncPolicies,
    CompanySyncRuntime,
    CompanySyncSources,
)
from trader.infra.http_contracts import HttpRequest, HttpResponse
from trader.infra.http_transport import RequestsHttpTransport


class _StructuredSources:
    def __init__(self, transport: RequestsHttpTransport) -> None:
        self.transport = transport

    def financial_observations(
        self, query: StructuredCompanyQuery, *, observed_at: datetime
    ) -> CompanyFinancialSourcePage:
        self.transport.get("https://example.test/financial", timeout=1)
        return CompanyFinancialSourcePage(1, 1, 0, 0, (), "a" * 64)

    def fetch(self, query: StructuredCompanyQuery, *, observed_at: datetime) -> StructuredCompanyPage:
        self.transport.get("https://example.test/page", timeout=1)
        return StructuredCompanyPage(query.component, 1, 1, 0)

    def pledge_day(self, observed_at: datetime) -> date:
        return observed_at.date()

    def annual_income(self, request: CompanyAnnualIncomeRequest, *, observed_at: datetime) -> NoReturn:
        raise AssertionError("no_applicable_contract_must_not_fetch_income")


class _DisclosureSource:
    def __init__(self, transport: RequestsHttpTransport) -> None:
        self.transport = transport

    def fetch(self, partition: DisclosurePartition, *, order: Literal["", "asc", "desc"] = "") -> DisclosurePage:
        self.transport.get("https://example.test/page", timeout=1)
        return DisclosurePage((), 0, False)

    def financial_reports(self, request: CompanyFinancialReportRequest, *, observed_at: datetime) -> NoReturn:
        raise AssertionError("no_financial_directory_query_expected")

    def split_queries(self, partition: DisclosurePartition) -> NoReturn:
        raise AssertionError("empty_page_must_not_be_split")

    def repair_queries(
        self, partition: DisclosurePartition, members: tuple[DisclosureSecurity, ...], *, missing_rows: int,
    ) -> NoReturn:
        raise AssertionError("empty_page_must_not_need_issuer_repair")

    def document_ready(self, item: Disclosure) -> NoReturn:
        raise AssertionError("no_exact_missing_dependency_must_not_plan_pdf")

    def document_payload_hash(self, item: Disclosure) -> NoReturn:
        raise AssertionError("no_pdf_fanout")

    def recover_document_transfer(self, item: Disclosure, size: int | None, digest: bytes) -> NoReturn:
        raise AssertionError("no_pdf_fanout")

    def verify_document_partial(self, item: Disclosure, *, expected_payload_hash: bytes | None, replace_missing: bool) -> NoReturn:
        raise AssertionError("no_pdf_fanout")

    def download_document(self, item: Disclosure, *, attempt_limit: int = 3) -> NoReturn:
        raise AssertionError("no_pdf_fanout")

    def extract_document(
        self, item: Disclosure, *, route: DocumentRoute = "standard", page_progress: Callable[[int, int], None] | None = None
    ) -> NoReturn:
        raise AssertionError("no_pdf_fanout")


def BuildCompanyRuntime(
    tmp_path: Path,
    *,
    observe_scope: Callable[[CompanySyncRoundScope, StructuredCompanyQuery], None] | None = None,
    financial_revision_proofs: tuple[CompanyFinancialRevisionProof, ...] = (),
) -> tuple[CompanySyncRuntime, SQLiteCompanyEvidenceReader, RequestsHttpTransport, list[str]]:
    policy, event_policy = SQLitePolicyFixture(), CompanyEventPolicyFixture()
    facts = SQLiteCompanyFactsIndex(tmp_path / "formal.sqlite3", event_policy=event_policy, sqlite_policy=policy)
    reader = SQLiteCompanyEvidenceReader(facts.path, event_policy=event_policy, sqlite_policy=policy)
    documents = CompanyDocumentFiles(tmp_path / "raw/text", max_text_characters=100000, max_bytes=1000000, reserve_bytes=1)
    sources_path = tmp_path / "company_sources.sqlite3"
    material = SQLiteCompanyMaterialIndex(sources_path, facts=facts, documents=documents,
        event_policy=event_policy, sqlite_policy=policy)
    normalized = SQLiteCompanyNormalizedIndex(sources_path, facts, event_policy=event_policy,
        sqlite_policy=policy, clean_material=lambda: None)
    journal = SQLiteCompanySyncRoundJournal(tmp_path / "journal.sqlite3", sqlite_policy=policy, publication_identity=reader.publication_identity)
    inputs = SQLiteCompanySyncInputs(sources_path, sqlite_policy=policy)
    physical: list[str] = []

    def execute(request: HttpRequest) -> HttpResponse:
        physical.append(request.url)
        return HttpResponse(200, b"ok")

    transport = RequestsHttpTransport(
        monotonic=lambda: 0, authorize=journal.authorize_request,
        observe=journal.observe_attempt, execute_request=execute,
    )
    source = _StructuredSources(transport)
    runtime = CompanySyncRuntime(
        CompanySyncDatabases(normalized, facts, material, journal, inputs),
        sources=CompanySyncSources(
            financial=source, ratio=source, annual=source, official=_DisclosureSource(transport), read_document=documents.read,
        ),
        policies=CompanySyncPolicies(
            event_policy=event_policy, sqlite_policy=policy, financial_revision_proofs=financial_revision_proofs,
        ),
        observers=CompanySyncObservers(scope=observe_scope),
    )
    return runtime, reader, transport, physical
