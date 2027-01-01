"""Plan missing financial cells and verify untrusted table coordinates against retained originals."""

from __future__ import annotations

import re
from dataclasses import dataclass, replace
from datetime import datetime
from decimal import ROUND_HALF_UP, Decimal

from trader.download.domain.company_evidence import CompanyFinancial
from trader.download.domain.company_financial_admission import (
    CompanyFinancialAdmission,
    CompanyQualifiedFinancialOriginal,
    MatchCompanyFinancialOriginal,
    ReadCompanyOriginalFinancialValues,
)
from trader.download.domain.company_financial_report import CompanyFinancialOriginalPeriod, ExtractCompanyFinancialReport
from trader.download.domain.company_source_records import CompanyFinancialField, CompanyFinancialSourceValues

SUPPLEMENT_FIELDS: tuple[CompanyFinancialField, ...] = (
    "book_value_per_share", "revenue_growth_pct", "parent_net_profit", "core_net_profit",
    "net_profit_growth_pct", "core_profit_growth_pct", "basic_eps", "roe_pct",
)
LOCATABLE_FIELDS = SUPPLEMENT_FIELDS[:2]


@dataclass(frozen=True, slots=True)
class CompanyCellLocation:
    code: str
    subject: str
    period: str
    field: str
    raw: str
    currency: str
    unit: str
    normalized: str
    url: str
    disclosed_at: str
    revision: str
    page: int
    line: int
    header: str


@dataclass(frozen=True, slots=True)
class CompanyLocationResult:
    status: str
    locations: tuple[CompanyCellLocation, ...]


def MissingCompanyFinancialFields(report: CompanyFinancial | None) -> tuple[CompanyFinancialField, ...]:
    if report is None:
        return SUPPLEMENT_FIELDS
    values = dict(CompanyFinancialSourceValues(report))
    return tuple(field for field in SUPPLEMENT_FIELDS if values[field] is None)


def CompanySupplementBlockers(
    original: CompanyQualifiedFinancialOriginal, remaining: tuple[CompanyFinancialField, ...],
) -> tuple[tuple[CompanyFinancialField, str], ...]:
    """A published non-numeric cell or a conflicting amount cannot be fixed by a better location."""
    if not remaining:
        return ()
    supplier, document = original.supplier, original.document
    if (CompanyFinancialOriginalPeriod(document) != supplier.financial.report_date
        or document.disclosure.codes != (supplier.financial.code,)
        or document.disclosure.published_at.date() != supplier.source_notice_at.date()):
        return tuple((field, "issuer_period_unverified") for field in remaining)
    report = ExtractCompanyFinancialReport(document)
    unavailable = {cell.field: cell.state for cell in report.cells if cell.state != "numeric"} if report else {}
    direct = ReadCompanyOriginalFinancialValues(supplier.financial, document, compare_supplier=False)
    published = dict(CompanyFinancialSourceValues(direct)) if direct else {}
    reasons: list[tuple[CompanyFinancialField, str]] = []
    for field in remaining:
        if field in unavailable:
            reasons.append((field, unavailable[field]))
        elif published.get(field) is not None:
            reasons.append((field, "source_value_conflict"))
    return tuple(reasons)


def _locate(
    original: CompanyQualifiedFinancialOriginal, cell: CompanyCellLocation,
    lines: list[str], cutoff: datetime,
) -> float | None:
    supplier = original.supplier
    document = original.document
    issuer = document.disclosure
    if (cell.code != supplier.financial.code or cell.subject != supplier.source_security_identity
        or cell.period != supplier.financial.report_date.isoformat() or cell.field not in LOCATABLE_FIELDS
        or cell.currency != supplier.currency or cell.url != issuer.url
        or cell.disclosed_at != issuer.published_at.isoformat() or cell.revision != issuer.digest
        or not 1 <= cell.line <= len(lines) or not cell.header.strip()):
        return None
    index = cell.line - 1
    if cell.page != 1 + sum(line.count("\f") for line in lines[:index + 1]):
        return None
    headers = [i for i in range(max(0, index - 15), index) if lines[i].strip() == cell.header]
    if len(headers) != 1 or "\f" in "".join(lines[headers[0]:index + 1]):
        return None
    header = "".join(cell.header.split())
    columns = re.split(r"(?:[ ]{2,}|\t)+", lines[index].strip())
    if cell.field == "book_value_per_share":
        if (cell.unit != "CNY/share" or "本报告期末上年度末" not in header or len(columns) < 3
            or "每股净资产" not in columns[0] or columns[1] != cell.raw):
            return None
    elif (cell.unit != "percentage_points" or "年初至报告期末比上年同期增减" not in header
          or len(columns) != 5 or not re.fullmatch(r"营业(?:总)?收入(?:[（(]元[）)])?", columns[0])
          or columns[4] != cell.raw or not cell.raw.endswith(("%", "％"))):
        return None
    raw = cell.raw.rstrip("%％").replace(",", "")
    if not all(re.fullmatch(r"[-+]?\d{1,18}(?:\.\d{1,12})?", number) for number in (raw, cell.normalized)):
        return None
    if Decimal(raw) != Decimal(cell.normalized):
        return None
    # Only reinterpret actual tab stops in the two original lines. Never insert a model-supplied
    # label, digit or sign, discard competing tables, or replace the original body in storage.
    normalized = lines.copy()
    for i in (headers[0], index):
        normalized[i] = lines[i].replace("\t", "  ")
    matched = MatchCompanyFinancialOriginal(supplier, replace(document, text="\n".join(normalized)), cutoff)
    if matched is None:
        return None
    value = matched.book_value_per_share if cell.field == "book_value_per_share" else matched.revenue_growth_pct
    if value is None:
        return None
    precision = Decimal(raw).as_tuple().exponent
    if not isinstance(precision, int) or len(Decimal(raw).as_tuple().digits) > 25:
        return None
    observed = Decimal(str(value))
    quantum = Decimal(1).scaleb(precision)
    if abs(observed - Decimal(raw)) >= quantum or observed.quantize(quantum, rounding=ROUND_HALF_UP) != Decimal(raw):
        return None
    return value


def RestoreCompanyLocations(
    original: CompanyQualifiedFinancialOriginal, positions: tuple[tuple[int, int, int], ...],
) -> CompanyLocationResult:
    """Recover only untrusted coordinates. All text and values must still be present in the current body."""
    lines = original.document.text.split("\n")
    supplier, issuer = original.supplier, original.document.disclosure
    cells = []
    for index, header, number in positions:
        if not 0 <= index < len(LOCATABLE_FIELDS) or not 1 <= header < number <= len(lines):
            raise ValueError("company_checkpoint_invalid")
        field = LOCATABLE_FIELDS[index]
        position, unit = (1, "CNY/share") if field == "book_value_per_share" else (4, "percentage_points")
        columns = re.split(r"(?:[ ]{2,}|\t)+", lines[number - 1].strip())
        if len(columns) <= position:
            raise ValueError("company_checkpoint_invalid")
        raw = columns[position]
        cells.append(CompanyCellLocation(
            supplier.financial.code, supplier.source_security_identity, supplier.financial.report_date.isoformat(),
            field, raw, supplier.currency, unit, raw.rstrip("%％").replace(",", ""), issuer.url,
            issuer.published_at.isoformat(), issuer.digest, 1 + sum(line.count("\f") for line in lines[:number]),
            number, lines[header - 1].strip(),
        ))
    return CompanyLocationResult("located", tuple(cells))


def VerifyCompanyLocations(
    original: CompanyQualifiedFinancialOriginal, result: CompanyLocationResult,
    missing: tuple[CompanyFinancialField, ...], cutoff: datetime,
) -> CompanyFinancialAdmission | None:
    """Constrain a location to one exact source and reuse the ordinary issuer parser and revision proof."""
    if result.status != "located" or not result.locations or original.revision.checked_through != cutoff:
        return None
    lines = original.document.text.split("\n")
    values: dict[str, float] = {}
    for cell in result.locations:
        if cell.field not in missing or cell.field in values:
            return None
        value = _locate(original, cell, lines, cutoff)
        if value is None:
            return None
        values[cell.field] = value
    report = CompanyFinancial(
        original.supplier.financial.code, original.supplier.financial.report_date, original.document.disclosure.published_at,
        *(values.get(name) for name, _ in CompanyFinancialSourceValues(original.supplier.financial)),
    )
    return CompanyFinancialAdmission(report, original.supplier, original.body_hash, original.revision)


__all__ = [
    "CompanyCellLocation", "CompanyLocationResult", "CompanySupplementBlockers", "LOCATABLE_FIELDS",
    "MissingCompanyFinancialFields",
    "RestoreCompanyLocations", "SUPPLEMENT_FIELDS", "VerifyCompanyLocations",
]
