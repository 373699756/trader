"""Bound company source requests before loading the audit and HTTP implementations."""

from __future__ import annotations

import math
import re
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from typing import TYPE_CHECKING, Literal
from zoneinfo import ZoneInfo

from scripts.download.company.options import CompanyOptions
from scripts.download.market.market_factor_budget import MARKET_SOURCE_LOOP_LIMIT_SECONDS, MARKET_TASK_LIMIT_SECONDS
from trader.download.domain.company_annual_income import CompanyAnnualIncomeRequest
from trader.download.domain.company_evidence import EvidenceMarket, StructuredCompanyQuery

if TYPE_CHECKING:
    from trader.download.domain.company_source_records import CompanyFinancialField

_SHANGHAI = ZoneInfo("Asia/Shanghai")
STRUCTURED_WINDOW_PAGE_LIMIT = 256
STRUCTURED_WINDOW_PAGE_SIZE = 500
ALTERNATIVE_FINANCIAL_FIELDS: tuple[CompanyFinancialField, ...] = (
    "basic_eps", "book_value_per_share", "revenue_growth_pct", "net_profit_growth_pct",
    "core_profit_growth_pct", "roe_pct", "parent_net_profit", "core_net_profit",
)


@dataclass(frozen=True, slots=True)
class CompanyFinancialRevisionRequest:
    code: str
    report_date: date

    def __post_init__(self) -> None:
        if (
            not isinstance(self.code, str) or re.fullmatch(r"[0-9]{6}", self.code) is None
            or not self.code.startswith(("0", "3", "6", "4", "8", "92"))
            or type(self.report_date) is not date
            or (self.report_date.month, self.report_date.day) not in ((3, 31), (6, 30), (9, 30), (12, 31))
        ):
            raise ValueError("company_financial_revision_request_invalid")


def BuildCompanyStructuredPageQuery(
    component: Literal["financial", "pledge", "unlock"],
    start: date | None,
    end: date | None,
    *,
    observed_at: datetime,
) -> StructuredCompanyQuery:
    """Bound an explicit sample, without discovering dates or following pages."""
    if observed_at.utcoffset() is None or type(start) is not date or type(end) is not date:
        raise ValueError("company_structured_page_window_required")
    today = observed_at.astimezone(_SHANGHAI).date()
    if component == "unlock":
        valid = today <= start <= end <= today + timedelta(days=180)
    else:
        valid = today - timedelta(days=365) <= start <= end <= today
        valid = valid and (end - start).days <= (6 if component == "financial" else 0)
    if not valid:
        raise ValueError("company_structured_page_window_invalid")
    return StructuredCompanyQuery(component, start, end)


def ValidateCompanyStructuredFinancialKeys(
    query: StructuredCompanyQuery,
    codes: tuple[str, ...],
    report_date: date | None,
) -> None:
    """Keep experimental key filters explicit and outside normal source queries."""
    if not codes and report_date is None:
        return
    if (query.component != "financial" or not 2 <= len(codes) <= 8 or len(set(codes)) != len(codes)
        or type(report_date) is not date or report_date > query.end):
        raise ValueError("company_structured_key_options_invalid")
    for code in codes:
        CompanyFinancialRevisionRequest(code, report_date)


def BuildCompanyStructuredWindowQuery(
    component: Literal["financial", "pledge", "unlock"], start: date | None, end: date | None,
    *, observed_at: datetime,
) -> StructuredCompanyQuery:
    if observed_at.utcoffset() is None or type(start) is not date or type(end) is not date:
        raise ValueError("company_structured_window_dates_required")
    today = observed_at.astimezone(_SHANGHAI).date()
    valid = (today <= start <= end <= today + timedelta(days=180)) if component == "unlock" else (
        today - timedelta(days=365) <= start <= end <= today
    )
    if not valid or component == "pledge" and start != end:
        raise ValueError("company_structured_window_dates_invalid")
    return StructuredCompanyQuery(component, start, end)


def ValidateCompanyFinancialAlternativeCodes(codes: tuple[str, ...]) -> None:
    if not 1 <= len(codes) <= 8 or len(set(codes)) != len(codes):
        raise ValueError("company_financial_alternative_codes_invalid")
    for code in codes:
        EvidenceMarket(code)


def BuildCompanySourceQuery(
    options: CompanyOptions,
    *,
    observed_at: datetime,
) -> StructuredCompanyQuery | CompanyAnnualIncomeRequest | CompanyFinancialRevisionRequest | None:
    """Check the same query at the public CLI, command builder and worker boundaries."""
    if not math.isfinite(options.source_timeout_seconds) or not 0 < options.source_timeout_seconds <= 30:
        raise ValueError("source timeout must be finite, greater than zero and at most 30 seconds")
    if not math.isfinite(options.market_source_loop_seconds) or not 0 < options.market_source_loop_seconds <= MARKET_SOURCE_LOOP_LIMIT_SECONDS:
        raise ValueError("--market-source-loop-seconds must be within 0..120")
    if not math.isfinite(options.market_task_seconds) or not 0 < options.market_task_seconds <= MARKET_TASK_LIMIT_SECONDS:
        raise ValueError("--market-task-seconds must be within 0..600")
    if not 1 <= options.field_source_rows <= 500 or options.field_source_rows != 5 and not options.field_sources_only:
        raise ValueError("--field-source-rows requires --field-sources-only and a value within 1..500")
    if options.field_source_schema and (not options.field_sources_only or options.field_source_rows != 1):
        raise ValueError("--field-source-schema requires --field-sources-only and --field-source-rows 1")
    if options.field_source_identities and (not options.field_sources_only or options.field_source_rows > 5):
        raise ValueError("--field-source-identities requires --field-sources-only and at most five rows")
    if sum((
        options.structured_page is not None, options.structured_window is not None, options.field_sources_only,
        options.financial_alternatives, options.st_name_history, options.annual_income_period is not None,
        options.financial_revision_period is not None, options.official_financial_baseline is not None,
    )) > 1:
        raise ValueError("company source modes are mutually exclusive")
    if options.st_name_history:
        if (
            options.action_identity != 'research-source-compare'
            or options.field_sources_only or options.annual_income_period is not None
            or options.financial_revision_period is not None
            or not 1 <= len(options.codes) <= 64 or len(set(options.codes)) != len(options.codes)
            or any(len(code) != 6 or not code.isascii() or not code.isdigit() or not code.startswith(('0', '3', '6'))
                   for code in options.codes)
            or not 1 <= options.st_rounds <= 5 or not 1 <= options.st_workers <= 4
            or options.source_timeout_seconds > 15
        ):
            raise ValueError('--st-name-history requires 1..64 unique Shanghai/Shenzhen codes, rounds 1..5, workers 1..4 and timeout <=15 seconds')
    elif options.st_rounds != 3 or options.st_workers != 2:
        raise ValueError('--st-rounds and --st-workers require --st-name-history')
    if options.official_financial_baseline is not None and options.official_financial_directory is None:
        raise ValueError("--official-financial-baseline requires --official-financial-directory")
    if options.official_financial_directory is not None and options.official_financial_baseline is None:
        raise ValueError("--official-financial-directory requires --official-financial-baseline")
    if options.structured_page is not None and (options.structured_start is None or options.structured_end is None):
        raise ValueError("--structured-page requires explicit --structured-start and --structured-end")
    if options.structured_page is None and options.structured_window is None and options.structured_report_date is not None:
        raise ValueError("--structured-report-date requires --structured-page financial")
    if options.financial_source_records and (
        options.action_identity != "research-source-compare" or options.structured_page != "financial"
        or options.codes or options.structured_report_date is not None
    ):
        raise ValueError("--financial-source-records requires --structured-page financial without key filters")
    if options.structured_window is not None:
        if options.structured_page is not None or options.codes or options.structured_report_date is not None:
            raise ValueError("--structured-window cannot select stock keys or another source mode")
        return BuildCompanyStructuredWindowQuery(
            options.structured_window, options.structured_start, options.structured_end,
            observed_at=observed_at,
        )
    elif options.structured_page is not None:
        structured_query = BuildCompanyStructuredPageQuery(
            options.structured_page, options.structured_start, options.structured_end,
            observed_at=observed_at,
        )
        ValidateCompanyStructuredFinancialKeys(structured_query, options.codes, options.structured_report_date)
        return structured_query
    elif options.structured_start is not None or options.structured_end is not None or options.structured_report_date is not None:
        raise ValueError("--structured-start and --structured-end require --structured-page")
    if options.financial_alternatives:
        if options.action_identity != "research-source-compare":
            raise ValueError("--financial-alternatives requires the sources action")
        ValidateCompanyFinancialAlternativeCodes(options.codes)
    if options.financial_revision_period is not None:
        if options.field_sources_only or options.annual_income_period is not None or len(options.codes) != 1:
            raise ValueError("--financial-revision-period requires one code and cannot be combined with other source modes")
        return CompanyFinancialRevisionRequest(options.codes[0], options.financial_revision_period)
    elif options.official_financial_baseline is not None:
        if options.codes or options.field_sources_only or options.annual_income_period is not None or options.st_name_history:
            raise ValueError("--official-financial-baseline cannot be combined with other source modes")
        if not options.official_financial_baseline.is_file():
            raise ValueError("--official-financial-baseline requires an existing database audit")
    elif options.annual_income_period is not None:
        if options.field_sources_only or len(options.codes) != 1:
            raise ValueError("--annual-income-period requires one code and cannot be combined with --field-sources-only")
        try:
            return CompanyAnnualIncomeRequest(options.codes[0], (options.annual_income_period,))
        except ValueError as exc:
            raise ValueError("annual income requires an A-share code and a December 31 period") from exc
    elif options.action_identity == "research-source-compare" and options.codes and not options.st_name_history and not options.financial_alternatives and options.structured_page is None:
        raise ValueError("--codes selects securities only with --annual-income-period or --financial-revision-period; other modes audit market-wide sources")
    return None
