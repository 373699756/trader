"""Immutable company evidence and resumable date-partition contracts."""

from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from enum import Enum
from typing import TYPE_CHECKING, Literal

if TYPE_CHECKING:
    from trader.download.domain.company_annual_income import CompanyAnnualIncome

from trader.download.domain.company_events import CompanyEventPolicy
from trader.download.domain.prepared_reference import PreparedReference

Market = Literal["sse", "szse", "bse"]
DocumentRepairMode = Literal["ocr", "limits"]
DocumentRoute = Literal["standard", "ocr", "limits"]
COMPANY_DOCUMENT_OCR_REQUIRED = "disclosure_document_ocr_required"


class CompanyDatabaseRole(str, Enum):
    SOURCES = "sources"
    FACTS = "facts"
    REQUEST_JOURNAL = "request_journal"


class CompanyDatabaseIncompatibleError(ValueError):
    """The rejected store is explicit; request allowances are never a re-download target."""

    def __init__(self, database_role: CompanyDatabaseRole) -> None:
        if not isinstance(database_role, CompanyDatabaseRole):
            raise ValueError("company_download_store_invalid")
        self.database_role = database_role
        super().__init__(f"company_download_structure_incompatible:{database_role.value}")


@dataclass(frozen=True)
class CompanyDocumentLimits:
    max_bytes: int
    max_pages: int
    max_text_characters: int

    def __post_init__(self) -> None:
        if not (
            1 <= self.max_bytes <= 64 * 1024 * 1024
            and 1 <= self.max_pages <= 1000
            and 80 <= self.max_text_characters <= 2_000_000
        ):
            raise ValueError("company_document_limits_invalid")


@dataclass(frozen=True)
class CompanySyncConfiguration:
    source_timeout_seconds: float
    document_download_timeout_seconds: float
    document_parse_timeout_seconds: float
    request_interval_seconds: float
    document_failure_retry_seconds: float
    document_transient_retry_seconds: float
    document_limits: CompanyDocumentLimits
    extended_document_limits: CompanyDocumentLimits
    document_ocr_timeout_seconds: float
    document_ocr_page_timeout_seconds: float
    document_ocr_max_pages: int
    document_ocr_dpi: int
    document_ocr_languages: str
    temporary_text_capacity_bytes: int
    temporary_disk_reserve_bytes: int
    raw_capacity_bytes: int
    raw_analysis_reserve_bytes: int
    directory_batch_pages: int
    document_batch_size: int
    document_workers: int
    text_workers: int
    ocr_workers: int
    document_queue_limit: int
    publication_batch_size: int
    publication_interval_seconds: float
    text_task_reserve_bytes: int
    ocr_task_reserve_bytes: int
    round_request_limit: int | None
    round_step_limit: int | None
    round_timeout_seconds: float | None

    def __post_init__(self) -> None:
        values = (
            self.source_timeout_seconds,
            self.document_download_timeout_seconds,
            self.document_parse_timeout_seconds,
            self.request_interval_seconds,
            self.document_failure_retry_seconds,
            self.document_transient_retry_seconds,
            self.document_ocr_timeout_seconds,
            self.document_ocr_page_timeout_seconds,
            self.publication_interval_seconds,
        )
        if (
            not 1 <= self.directory_batch_pages <= 100
            or not 1 <= self.document_workers <= 8
            or not 1 <= self.text_workers <= 8
            or not 1 <= self.ocr_workers <= 4
            or not 1 <= self.document_batch_size <= self.document_queue_limit <= 128
            or not 1 <= self.publication_batch_size <= self.document_queue_limit
            or self.publication_interval_seconds <= 0
            or self.text_task_reserve_bytes < self.extended_document_limits.max_text_characters * 8
            or self.ocr_task_reserve_bytes < 300 * 1024 * 1024
            or self.text_workers * self.text_task_reserve_bytes + self.ocr_workers * self.ocr_task_reserve_bytes > self.raw_analysis_reserve_bytes
            or not 1 <= self.document_ocr_max_pages <= 200
            or not 72 <= self.document_ocr_dpi <= 300
            or not 0 < self.document_ocr_timeout_seconds <= 600
            or not 0 < self.document_ocr_page_timeout_seconds <= self.document_ocr_timeout_seconds
            or not self.document_ocr_languages
            or self.temporary_text_capacity_bytes < self.extended_document_limits.max_text_characters * 4
            or self.temporary_disk_reserve_bytes < 1
            or not self.temporary_text_capacity_bytes <= self.raw_analysis_reserve_bytes < self.raw_capacity_bytes
            or self.raw_analysis_reserve_bytes < 320 * 1024 * 1024
            or any(not part.replace("_", "").isalnum() for part in self.document_ocr_languages.split("+"))
            or self.extended_document_limits.max_bytes < self.document_limits.max_bytes
            or self.extended_document_limits.max_pages < self.document_limits.max_pages
            or self.extended_document_limits.max_text_characters < self.document_limits.max_text_characters
        ):
            raise ValueError("company_batch_configuration_invalid")
        if (
            (self.round_request_limit is not None and (type(self.round_request_limit) is not int or not 0 <= self.round_request_limit <= 2048))
            or (self.round_step_limit is not None and (type(self.round_step_limit) is not int or not 1 <= self.round_step_limit <= 4096))
            or (self.round_timeout_seconds is not None and (type(self.round_timeout_seconds) not in {int, float} or not 1 <= self.round_timeout_seconds <= 28_800))
        ):
            raise ValueError("company_round_configuration_invalid")
        if (
            any(not math.isfinite(value) for value in values)
            or not 0 < self.source_timeout_seconds <= 8
            or not self.source_timeout_seconds <= self.document_download_timeout_seconds <= 120
            or self.document_parse_timeout_seconds <= 0
            or self.request_interval_seconds < 1
            or self.document_failure_retry_seconds <= 0
            or self.document_transient_retry_seconds <= 0
        ):
            raise ValueError("company_sync_configuration_invalid")


class CompanyInputValidationFailure(ValueError):
    """A received supplier response violates the requested company input contract."""


class CompanySourceFailure(RuntimeError):
    def __init__(
        self, category: Literal[
            "access_denied", "rate_limited", "http_error", "http_transport_error", "timeout",
            "http_compressed_body_invalid", "http_content_encoding_unsupported", "http_response_too_large",
        ], *, status_code: int | None = None
    ) -> None:
        self.category = category
        self.status_code = status_code
        super().__init__(category)


class DisclosureCoverageMismatchError(CompanyInputValidationFailure):
    def __init__(self, missing_rows: int, *, refresh_required: bool = False) -> None:
        self.missing_rows = missing_rows
        self.refresh_required = refresh_required
        super().__init__("cninfo_query_coverage_mismatch")


@dataclass(frozen=True)
class CompanyListing:
    code: str
    listed_on: date

    def __post_init__(self) -> None:
        EvidenceMarket(self.code)


@dataclass(frozen=True)
class CompanyEvidenceRequest:
    codes: tuple[str, ...]
    observed_at: datetime
    configuration: CompanySyncConfiguration
    event_policy: CompanyEventPolicy
    stock_names: tuple[tuple[str, str], ...] = ()
    listings: tuple[CompanyListing, ...] = ()

    @classmethod
    def from_reference(
        cls,
        reference: PreparedReference,
        observed_at: datetime,
        configuration: CompanySyncConfiguration,
        event_policy: CompanyEventPolicy,
    ) -> CompanyEvidenceRequest:
        population = reference.eligible_universe
        return cls(
            codes=tuple(item.code for item in population),
            observed_at=observed_at,
            configuration=configuration,
            event_policy=event_policy,
            stock_names=tuple((item.code, item.name) for item in population),
            listings=tuple(CompanyListing(item.code, item.listed_on) for item in population),
        )

    def __post_init__(self) -> None:
        if self.observed_at.utcoffset() is None:
            raise ValueError("company_evidence_request_invalid")
        if len({item.code for item in self.listings}) != len(self.listings) or any(
            item.code not in self.codes or item.listed_on > self.observed_at.date() for item in self.listings
        ):
            raise ValueError("company_listing_identity_invalid")


@dataclass(frozen=True)
class StructuredCompanyQuery:
    component: Literal["financial", "pledge", "unlock"]
    start: date
    end: date
    page: int = 1
    expected_rows: int | None = None
    received_rows: int = 0

    def __post_init__(self) -> None:
        if (
            self.component not in {"financial", "pledge", "unlock"}
            or self.start > self.end
            or self.page < 1
            or self.received_rows < 0
            or (self.expected_rows is not None and self.expected_rows < self.received_rows)
        ):
            raise ValueError("structured_query_invalid")


@dataclass(frozen=True)
class CompanyLatestFinancialQuery(StructuredCompanyQuery):
    """Scan the report-ordered market or resolve a bounded remaining set of issuers."""

    securities: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        super().__post_init__()
        if (self.component != "financial" or self.securities != tuple(sorted(set(self.securities)))
            or len(self.securities) > 8 or any(not (len(code) == 6 and code.isascii() and code.isdigit()) for code in self.securities)):
            raise ValueError("company_latest_financial_query_invalid")


@dataclass(frozen=True)
class Disclosure:
    source: str
    identity: str
    codes: tuple[str, ...]
    title: str
    published_at: datetime
    url: str
    digest: str
    kind: Literal["announcement", "news"] = "announcement"

    def __post_init__(self) -> None:
        if (
            not self.source
            or not self.identity
            or not self.title
            or not self.codes
            or self.published_at.utcoffset() is None
            or self.kind not in {"announcement", "news"}
        ):
            raise ValueError("company_disclosure_invalid")
        for code in self.codes:
            EvidenceMarket(code)


@dataclass(frozen=True)
class DisclosureSecurity:
    code: str
    org_id: str

    def __post_init__(self) -> None:
        EvidenceMarket(self.code)
        if not self.org_id or len(self.org_id) > 80 or any(c in self.org_id for c in ";,|\n\r"):
            raise ValueError("cninfo_security_invalid")


@dataclass(frozen=True)
class DisclosureQuery:
    plate: str
    securities: tuple[DisclosureSecurity, ...] = ()

    def __post_init__(self) -> None:
        if self.plate not in {"szmb", "szcy", "shmb", "shkcp", "bj"} or len(self.securities) > 32:
            raise ValueError("cninfo_query_invalid")
        if len({item.code for item in self.securities}) != len(self.securities):
            raise ValueError("cninfo_query_invalid")

    @property
    def key(self) -> str:
        return self.plate + "|" + ";".join(f"{item.code},{item.org_id}" for item in self.securities)


@dataclass(frozen=True)
class DisclosurePartition:
    market: Market
    start: date
    end: date
    page: int = 1
    expected_rows: int | None = None
    received_rows: int = 0
    query: DisclosureQuery | None = None
    page_size: int = 30
    filter_identity: str = "all_announcements"

    def __post_init__(self) -> None:
        if self.start > self.end or self.page < 1 or self.received_rows < 0:
            raise ValueError("invalid disclosure partition")
        if self.page_size not in {30, 50, 100} or self.filter_identity != "all_announcements":
            raise ValueError("company_query_contract_invalid")


@dataclass(frozen=True)
class DisclosurePartitionRetry:
    retry_at: datetime
    failure: str


@dataclass(frozen=True)
class DisclosurePage:
    rows: tuple[Disclosure, ...]
    total: int
    has_more: bool

    def validate_sample(self, partition: DisclosurePartition) -> None:
        """Check what the response alone proves, even without a saved cursor."""
        size = len(self.rows)
        if size > partition.page_size or (self.has_more and not size):
            raise CompanyInputValidationFailure("cninfo_page_count_inconsistent")
        if partition.page == 1 and not self.has_more and size != self.total:
            raise CompanyInputValidationFailure("cninfo_page_truncated")
        if size > self.total or (self.has_more and size == self.total):
            raise CompanyInputValidationFailure("cninfo_page_count_inconsistent")
        links = tuple((item.identity, code) for item in self.rows for code in item.codes)
        if len(links) != len(set(links)):
            raise CompanyInputValidationFailure("cninfo_duplicate_page_links")
        if len({item.identity for item in self.rows}) != len({(item.identity, item.digest) for item in self.rows}):
            raise CompanyInputValidationFailure("cninfo_partition_changed")

    def validate_cursor(self, partition: DisclosurePartition) -> None:
        self.validate_sample(partition)
        if partition.page > 100 or self.total > 100 * partition.page_size:
            raise CompanyInputValidationFailure("cninfo_page_limit")
        if partition.page == 100 and self.has_more:
            raise CompanyInputValidationFailure("cninfo_page_count_inconsistent")
        if partition.expected_rows is not None and partition.expected_rows != self.total:
            raise CompanyInputValidationFailure("cninfo_partition_changed")
        if partition.page > 1 and (not self.rows or partition.received_rows < partition.page - 1):
            raise CompanyInputValidationFailure("cninfo_page_count_inconsistent")
        received = partition.received_rows + len(self.rows)
        if not self.has_more and received != self.total:
            raise CompanyInputValidationFailure("cninfo_page_truncated")
        if self.has_more and received >= self.total:
            raise CompanyInputValidationFailure("cninfo_page_count_inconsistent")


@dataclass(frozen=True)
class CompanyFinancial:
    code: str
    report_date: date
    published_at: datetime
    basic_eps: float | None
    book_value_per_share: float | None
    revenue_growth_pct: float | None
    net_profit_growth_pct: float | None
    core_profit_growth_pct: float | None
    roe_pct: float | None
    parent_net_profit: float | None
    core_net_profit: float | None

    def __post_init__(self) -> None:
        EvidenceMarket(self.code)
        if self.published_at.utcoffset() is None or any(
            value is not None and (isinstance(value, bool) or not math.isfinite(value))
            for value in (
                self.basic_eps,
                self.book_value_per_share,
                self.revenue_growth_pct,
                self.net_profit_growth_pct,
                self.core_profit_growth_pct,
                self.roe_pct,
                self.parent_net_profit,
                self.core_net_profit,
            )
        ):
            raise ValueError("company_financial_invalid")


@dataclass(frozen=True)
class CompanyRatio:
    code: str
    day: date
    ratio_pct: float

    def __post_init__(self) -> None:
        EvidenceMarket(self.code)
        if not math.isfinite(self.ratio_pct) or not 0 <= self.ratio_pct <= 100:
            raise ValueError("company_ratio_invalid")


@dataclass(frozen=True)
class CompanyDocument:
    disclosure: Disclosure
    text: str
    checked: bool
    terminal_failure: bool = False


@dataclass(frozen=True)
class DocumentRetry:
    failure: str
    retry_after: datetime
    ocr_policy: str


@dataclass(frozen=True)
class CompanyDocumentExtraction:
    text: str
    method: Literal["text", "ocr"]
    payload_hash: bytes
    policy_id: str
    quality: float | None = None

    def __post_init__(self) -> None:
        if (
            len(self.text.strip()) < 80
            or len(self.payload_hash) != 32
            or not self.policy_id
            or (self.quality is not None and not 0 <= self.quality <= 100)
        ):
            raise ValueError("company_document_extraction_invalid")


@dataclass(frozen=True)
class CompanyOcrDiagnostic:
    phase: Literal["metadata", "render", "recognition", "quality"]
    page: int
    pages: int
    characters: int
    confidence: float | None
    segmentation_mode: int


class CompanyDocumentFailure(ValueError):
    def __init__(
        self, reason: str, *, payload_hash: bytes | None = None, diagnostic: CompanyOcrDiagnostic | None = None
    ) -> None:
        if not reason.startswith("disclosure_document_") or (payload_hash is not None and len(payload_hash) != 32):
            raise ValueError("company_document_failure_invalid")
        self.reason = reason
        self.payload_hash = payload_hash
        self.diagnostic = diagnostic
        super().__init__(reason)


@dataclass(frozen=True)
class CompanyDocumentPolicies:
    standard: str
    ocr: str
    limits: str

    def __post_init__(self) -> None:
        if not all((self.standard, self.ocr, self.limits)) or len({self.standard, self.ocr, self.limits}) != 3:
            raise ValueError("company_document_policies_invalid")

    def for_route(self, route: DocumentRoute) -> str:
        return {"standard": self.standard, "ocr": self.ocr, "limits": self.limits}[route]

    @property
    def ocr_retry(self) -> str:
        """Bind local failure attempts without changing the frozen source plan or valid outputs."""
        return f"{self.ocr}:sparse=psm11_sauvola_rotate:layout=4/3"


@dataclass(frozen=True)
class CompanyDocumentTask:
    disclosure: Disclosure
    route: DocumentRoute


@dataclass(frozen=True)
class CompanyEvidenceInput:
    code: str
    published_at: datetime
    window_start: date
    window_end: date
    version: str
    announcements: tuple[CompanyDocument, ...]
    announcement_complete: bool
    financials: tuple[CompanyFinancial, ...]
    pledge: CompanyRatio | None
    unlocks: tuple[CompanyRatio, ...]
    unlock_checked: bool
    news: tuple[Disclosure, ...]
    news_checked: bool
    failures: tuple[str, ...]
    source_checked_at: datetime | None = None
    unlock_checked_at: datetime | None = None
    unlock_coverage_end: date | None = None
    superseded_evidence_ids: tuple[str, ...] = ()
    annual_incomes: tuple[CompanyAnnualIncome, ...] = ()

    def __post_init__(self) -> None:
        EvidenceMarket(self.code)
        if (
            self.published_at.utcoffset() is None
            or self.window_start > self.window_end
            or any(
                type(flag) is not bool for flag in (self.announcement_complete, self.unlock_checked, self.news_checked)
            )
            or any(not isinstance(item, str) for item in self.failures)
        ):
            raise ValueError("company_snapshot_invalid")


@dataclass(frozen=True)
class StructuredCompanyPage:
    component: Literal["financial", "pledge", "unlock"]
    page: int
    pages: int
    total: int
    financials: tuple[CompanyFinancial, ...] = ()
    ratios: tuple[CompanyRatio, ...] = ()
    raw_count: int | None = None

    def __post_init__(self) -> None:
        if (
            self.component not in {"financial", "pledge", "unlock"}
            or not 1 <= self.page <= self.pages
            or self.total < 0
            or not len(self.financials) + len(self.ratios) <= self.row_count <= self.total
        ):
            raise ValueError("structured_page_invalid")

    @property
    def row_count(self) -> int:
        return len(self.financials) + len(self.ratios) if self.raw_count is None else self.raw_count


_OCR_FAILURES = frozenset(
    {
        COMPANY_DOCUMENT_OCR_REQUIRED,
        "disclosure_document_no_text",
        "disclosure_document_short_text",
        "disclosure_document_unreadable",
        "disclosure_document_text_unavailable",
        "disclosure_document_ocr_unavailable",
        "disclosure_document_ocr_language_unavailable",
        "disclosure_document_ocr_timeout",
        "disclosure_document_ocr_timeout_exhausted",
        "disclosure_document_ocr_unreadable",
        "disclosure_document_ocr_low_quality",
        "disclosure_document_ocr_page_limit",
        "disclosure_document_ocr_resource_limit",
    }
)
_LIMIT_FAILURES = frozenset(
    {
        "disclosure_document_oversized",
        "disclosure_document_page_limit",
        "disclosure_document_expanded_page_limit",
        "disclosure_document_text_limit",
    }
)
_TRANSIENT_FAILURES = frozenset(
    {
        "FileNotFoundError",
        "company_local_document_missing",
        "disclosure_document_ocr_timeout",
        "timeout",
        "HttpConnectionError",
        "HttpError",
        "http_transport_failed",
        "http_transport_error",
        "http_compressed_body_invalid",
        "http_408",
        "disclosure_document_parse_timeout",
        "access_denied",
        "rate_limited",
    } | {f"http_{status}" for status in range(500, 600)}
)


def CompanyDocumentRouteForFailure(failure: str) -> DocumentRoute:
    if failure in _OCR_FAILURES:
        return "ocr"
    if failure in _LIMIT_FAILURES:
        return "limits"
    return "standard"


def IsTransientCompanyDocumentFailure(failure: str) -> bool:
    return failure in _TRANSIENT_FAILURES


def CompanyDocumentFailureRules() -> tuple[tuple[str, DocumentRoute, bool], ...]:
    failures = _OCR_FAILURES | _LIMIT_FAILURES | _TRANSIENT_FAILURES
    return tuple(
        (failure, CompanyDocumentRouteForFailure(failure), IsTransientCompanyDocumentFailure(failure))
        for failure in sorted(failures)
    )


def BuildCompanyDocumentPolicies(
    configuration: CompanySyncConfiguration,
    ocr_identity: str,
    *,
    text_identity: str = "poppler-path",
) -> CompanyDocumentPolicies:
    limits = configuration.document_limits
    expanded = configuration.extended_document_limits
    return CompanyDocumentPolicies(
        standard=(
            f"text_4:{text_identity}:retry_inputs=1:timeout={configuration.document_parse_timeout_seconds:g}:"
            f"{limits.max_bytes}:{limits.max_pages}:{limits.max_text_characters}"
        ),
        ocr=(
            f"ocr_4:psm6_3:retry_layout=resolution_rotate_layout_each_page_bounded_attempts:retry2:edge4096:{ocr_identity}:timeout={configuration.document_ocr_timeout_seconds:g}:"
            f"page_timeout={configuration.document_ocr_page_timeout_seconds:g}:"
            f"{configuration.document_ocr_max_pages}:{configuration.document_ocr_dpi}:"
            f"{configuration.document_ocr_languages}"
        ),
        limits=f"limits_1:{expanded.max_bytes}:{expanded.max_pages}:{expanded.max_text_characters}",
    )


def CompanyDocumentOutputIdentity(policy: str) -> str:
    """Recovery policies reopen failures without invalidating complete successful outputs."""
    return ":".join(part for part in policy.split(":") if not part.startswith(("timeout=", "page_timeout=", "retry_layout=", "retry_inputs=")))


def EvidenceMarket(code: str) -> Market:
    if len(code) != 6 or not code.isdigit():
        raise ValueError("invalid stock code")
    return "sse" if code.startswith(("6", "900")) else "bse" if code.startswith(("4", "8", "9")) else "szse"


def DisclosureMonths(start: date, end: date) -> tuple[tuple[date, date], ...]:
    ranges: list[tuple[date, date]] = []
    while start <= end:
        next_month = (start.replace(day=28) + timedelta(days=4)).replace(day=1)
        stop = min(end, next_month - timedelta(days=1))
        ranges.append((start, stop))
        start = stop + timedelta(days=1)
    return tuple(ranges)


__all__ = [
    "BuildCompanyDocumentPolicies",
    "CompanyDocumentOutputIdentity",
    "CompanyDocumentExtraction",
    "CompanyDocumentFailure",
    "CompanyOcrDiagnostic",
    "CompanyDocumentFailureRules",
    "CompanyDocumentPolicies",
    "CompanyDocumentRouteForFailure",
    "COMPANY_DOCUMENT_OCR_REQUIRED",
    "CompanyDocumentTask",
    "DisclosureCoverageMismatchError",
    "DisclosureSecurity",
    "DisclosureQuery",
    "CompanySyncConfiguration",
    "CompanyDocumentLimits",
    "CompanyEvidenceRequest",
    "CompanyListing",
    "StructuredCompanyQuery",
    "CompanyLatestFinancialQuery",
    "CompanyDocument",
    "DocumentRetry",
    "DocumentRepairMode",
    "DocumentRoute",
    "CompanyEvidenceInput",
    "CompanyDatabaseIncompatibleError",
    "CompanyDatabaseRole",
    "CompanyFinancial",
    "CompanyRatio",
    "Disclosure",
    "DisclosureMonths",
    "DisclosurePage",
    "DisclosurePartition",
    "DisclosurePartitionRetry",
    "EvidenceMarket",
    "Market",
    "IsTransientCompanyDocumentFailure",
    "StructuredCompanyPage",
    "CompanySourceFailure",
    "CompanyInputValidationFailure",
]
