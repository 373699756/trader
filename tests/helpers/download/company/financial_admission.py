"""Match issuer quarterly statements against a dated supplier observation."""

from __future__ import annotations

from datetime import date, datetime, timedelta

from tests.helpers.download.company.company_financial_report import AT, BODY
from trader.download.domain.company_evidence import CompanyFinancial
from trader.download.domain.company_source_records import (
    CompanyFinancialMissingField,
    CompanyFinancialSourceObservation,
    CompanyFinancialSourceRecordHash,
    CompanyFinancialSourceValues,
)


ADMISSION_CUTOFF = AT + timedelta(days=1)
REPORT_PERIOD = date(2026, 9, 30)
_PARENT = "归属于上市公司股东的净利润（元）  80.00  12.00%  -170.00  -16.08%\n"
ORIGINAL_REPORT = BODY.replace("归属于上市公司股东的扣除", _PARENT + "归属于上市公司股东的扣除")


def AdmissionObservation(
    *,
    updated_at: datetime | None = AT,
    notice_at: datetime = AT,
    core: float | None = 2.0,
    growth: float | None = 20.0,
    net_growth: float | None = -16.081055793029,
) -> CompanyFinancialSourceObservation:
    report = CompanyFinancial("600001", REPORT_PERIOD, notice_at, 0.0, 9.0, growth, net_growth, None, -0.0, -170.0, core)
    identity = "600001.SH"
    return CompanyFinancialSourceObservation(
        report, identity, notice_at, updated_at, ADMISSION_CUTOFF, "CNY",
        CompanyFinancialSourceRecordHash(report, identity, notice_at, updated_at, "CNY"),
        tuple(CompanyFinancialMissingField(field) for field, value in CompanyFinancialSourceValues(report) if value is None),
    )
