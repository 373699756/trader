"""Annual revenue travels through the real source decoder, ledger and formal reader."""

import json
from dataclasses import replace
from datetime import date, datetime
from zoneinfo import ZoneInfo

from tests.helpers.download.company import company_evidence as fixtures
from tests.helpers.download.company_resources import CompanyResearchFixture
from trader.download.domain.company_annual_income import CompanyAnnualIncome
from trader.download.domain.company_evidence import (
    CompanyFinancial,
    Disclosure,
    DisclosurePage,
    DisclosurePartition,
    StructuredCompanyPage,
    StructuredCompanyQuery,
)
from trader.download.domain.company_facts import CompanyFacts
from trader.download.infra.company_fact_rows import ReadCompanyFactRows
from trader.infra.http_contracts import HttpResponse
from trader.infra.sqlite_connection import SQLiteSession

_ZONE = ZoneInfo("Asia/Shanghai")

ANNUAL_REPORTED_AT = datetime(2026, 4, 17, tzinfo=_ZONE)

CONTRACT_SIGNED_AT = datetime(2026, 5, 20, tzinfo=_ZONE)

ANNUAL_PERIOD = date(2025, 12, 31)

OPERATING_REVENUE = 168_838_102_514.79

TOTAL_OPERATING_INCOME = 172_054_171_890.91


def AnnualFinancial(
    *, report_date: date = ANNUAL_PERIOD, published_at: datetime = ANNUAL_REPORTED_AT, basic_eps: float | None = 1
) -> CompanyFinancial:
    return CompanyFinancial("600001", report_date, published_at, basic_eps, 1, 1, 1, 1, 1, 1, 1)


def AnnualReportRow() -> dict[str, object]:
    return {
        "SECUCODE": "600001.SH", "SECURITY_CODE": "600001", "REPORT_DATE": "2025-12-31 00:00:00",
        "REPORT_TYPE": "年报", "NOTICE_DATE": "2026-04-17 00:00:00", "UPDATE_DATE": "2026-04-17 00:00:00",
        "CURRENCY": "CNY", "OPERATE_INCOME": OPERATING_REVENUE,
        "TOTAL_OPERATE_INCOME": TOTAL_OPERATING_INCOME,
    }


class AnnualReportSession:
    def __init__(self, row: dict[str, object] | None = None, *, html: str | None = None) -> None:
        self.row = AnnualReportRow() if row is None else row
        self.html = '<input id="hidctype" value="4" />' if html is None else html
        self.requests: list[tuple[str, dict[str, object]]] = []

    def get(self, url: str, **kwargs: object) -> HttpResponse:
        self.requests.append((url, kwargs))
        if url.endswith("/Index"):
            return HttpResponse(200, self.html.encode())
        return HttpResponse(200, json.dumps({"data": [self.row]}).encode())


def AnnualIncome(
    *,
    report_date: date = ANNUAL_PERIOD,
    updated_at: datetime = ANNUAL_REPORTED_AT,
    observed_at: datetime = fixtures.NOW,
    currency: str = "CNY",
    operating_revenue: float | None = OPERATING_REVENUE,
    record_hash: str = "a" * 64,
) -> CompanyAnnualIncome:
    return CompanyAnnualIncome(
        "600001", report_date, ANNUAL_REPORTED_AT, updated_at, observed_at, currency, operating_revenue, record_hash
    )


def ReadAnnualFacts(index: CompanyResearchFixture) -> CompanyFacts:
    with SQLiteSession(index.facts_path) as connection:
        return ReadCompanyFactRows(connection, ("600001",))[0]


def PublishAnnualContract(
    index: CompanyResearchFixture, *, reference: str = "公司2025年度经审计的营业收入", known_annual: bool = True
) -> Disclosure:
    item = replace(
        fixtures.DisclosureFixture("contract-income", "关于签订重大合同的公告"), published_at=CONTRACT_SIGNED_AT
    )
    partition = DisclosurePartition("sse", CONTRACT_SIGNED_AT.date(), CONTRACT_SIGNED_AT.date())
    index.commit_page(partition, DisclosurePage((item,), 1, False), fixtures.NOW)
    text = (
        "本公司已签订正式合同，合同已生效。合同金额人民币2亿元（不含税）。"
        f"本合同的金额与{reference}进行比较。"
        "本公告仅说明上述合同的既有事实，公司将按照相关规定持续披露后续进展，相关资料以本次正式披露为准。"
    )
    index.commit_document(item, fixtures.DocumentExtraction(text), fixtures.NOW)
    if known_annual:
        financial = AnnualFinancial()
        query = StructuredCompanyQuery("financial", ANNUAL_REPORTED_AT.date(), fixtures.NOW.date())
        index.commit_structured(query, StructuredCompanyPage("financial", 1, 1, 1, financials=(financial,)), fixtures.NOW)
    index.publish(item.codes, fixtures.NOW)
    return item
