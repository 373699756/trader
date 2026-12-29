"""Only real supplier operations used by the finite company round."""

from collections.abc import Callable
from datetime import date, datetime
from typing import Literal, Protocol

from trader.download.domain.company_annual_income import CompanyAnnualIncome, CompanyAnnualIncomeRequest
from trader.download.domain.company_evidence import (
    CompanyDocumentExtraction,
    Disclosure,
    DisclosurePage,
    DisclosurePartition,
    DisclosureQuery,
    DisclosureSecurity,
    DocumentRoute,
    StructuredCompanyPage,
    StructuredCompanyQuery,
)
from trader.download.domain.company_financial_report import CompanyFinancialReportRequest
from trader.download.domain.company_source_records import CompanyFinancialSourcePage


class CompanyFinancialObservationSourcePort(Protocol):
    def financial_observations(self,query:StructuredCompanyQuery,*,observed_at:datetime)->CompanyFinancialSourcePage: ...


class CompanyRatioSourcePort(Protocol):
    def pledge_day(self,observed_at:datetime)->date: ...
    def fetch(self,query:StructuredCompanyQuery,*,observed_at:datetime)->StructuredCompanyPage: ...


class CompanyAnnualIncomeSourcePort(Protocol):
    def annual_income(self,request:CompanyAnnualIncomeRequest,*,observed_at:datetime)->tuple[CompanyAnnualIncome,...]: ...


class CompanyOfficialDocumentSourcePort(Protocol):
    def financial_reports(self, request: CompanyFinancialReportRequest, *, observed_at: datetime) -> tuple[Disclosure, ...]: ...
    def fetch(self,partition:DisclosurePartition,*,order:Literal["","asc","desc"]="")->DisclosurePage: ...
    def split_queries(self,partition:DisclosurePartition)->tuple[DisclosureQuery,...]: ...
    def repair_queries(
        self, partition: DisclosurePartition, members: tuple[DisclosureSecurity, ...], *, missing_rows: int,
    ) -> tuple[DisclosureQuery, ...]: ...
    def document_ready(self,item:Disclosure)->bool: ...
    def document_payload_hash(self,item:Disclosure)->bytes|None: ...
    def recover_document_transfer(self, item: Disclosure, size: int | None, digest: bytes) -> bool: ...
    def verify_document_partial(self, item: Disclosure, *, expected_payload_hash: bytes | None, replace_missing: bool) -> bool: ...
    def download_document(self,item:Disclosure,*,attempt_limit:int=3)->None: ...
    def extract_document(self,item:Disclosure,*,route:DocumentRoute="standard",
                         page_progress:Callable[[int,int],None]|None=None)->CompanyDocumentExtraction: ...
