"""Finite company processing and business completeness are different conclusions."""

import hashlib
from dataclasses import dataclass
from datetime import date, datetime
from enum import Enum
from math import isfinite
from typing import Literal
from zoneinfo import ZoneInfo

from trader.download.domain.company_annual_income import CompanyAnnualIncomeRequest
from trader.download.domain.company_evidence import (
    DisclosurePartition,
    DocumentRoute,
    EvidenceMarket,
    StructuredCompanyQuery,
)
from trader.download.domain.company_financial_report import CompanyFinancialReportRequest
from trader.infra.serialization.canonical_codec import CanonicalDigest


class CompanySyncFamily(str,Enum):
    FINANCIAL="financial"
    PLEDGE="pledge"
    UNLOCK="unlock"
    ANNOUNCEMENTS="announcements"
    ANNUAL_INCOME="annual_income"
    FIELDS="fields"


COMPANY_SYNC_FAMILIES = tuple(CompanySyncFamily)

# These gaps can remain after the source inventory and publication have both
# been reconciled. A new or misplaced reason must keep the command pending.
_EVIDENCE_GAPS = {
    CompanySyncFamily.FINANCIAL: (
        "latest_financial_population_unverified",
        "financial_first_disclosure_revision_unverified",
        "latest_financial_revision_conflict",
        "financial_rows_skipped",
    ),
    CompanySyncFamily.PLEDGE: (
        "pledge_total_share_denominator_unverified", "pledge_population_coverage_unverified",
        "pledge_query_unverified", "pledge_observation_missing", "pledge_summary_missing",
    ),
    CompanySyncFamily.UNLOCK: (
        "unlock_total_share_denominator_unverified", "unlock_population_coverage_unverified",
        "unlock_query_unverified", "unlock_observations_unsupported", "unlock_listing_missing", "unlock_schedule_missing",
    ),
    CompanySyncFamily.ANNOUNCEMENTS: (
        "persistent_risk_initial_state_unverified",
        "issuer_revision_relationship_unverified",
        "announcement_required_material_not_fully_verified",
        "latest_announcement_original_unverified",
        "financial_original_unverified",
        "research_material_deferred",
    ),
    CompanySyncFamily.ANNUAL_INCOME: (
        "annual_income_disclosure_unverified",
        "annual_income_reference_year_unverified",
        "annual_income_outside_window",
        "annual_income_value_or_version_unverified",
    ),
    CompanySyncFamily.FIELDS: ("field_proof_incomplete",),
}


@dataclass(frozen=True, slots=True)
class CompanyStructuredDownloadProgress:
    """Persisted pages and raw supplier rows for a single structured query."""

    family: CompanySyncFamily
    accepted_pages: int
    expected_pages: int
    accepted_rows: int
    expected_rows: int


@dataclass(frozen=True, slots=True)
class CompanyDisclosureDownloadProgress:
    """A durable directory action and cumulative rows for its exact partition."""

    partition: DisclosurePartition
    state: Literal["accepted", "recovered", "split", "reconciled"]
    accepted_rows: int | None
    expected_rows: int | None


@dataclass(frozen=True, slots=True)
class CompanyDocumentDownloadProgress:
    """One durable original file or material registration for an announcement."""

    code: str
    source: str
    reused: bool
    recovered: bool
    official_id: str
    state: Literal["downloaded", "processed"] = "processed"


@dataclass(frozen=True, slots=True)
class CompanyUnusedReportProgress:
    source: str
    official_id: str
    record_hash: str


@dataclass(frozen=True, slots=True)
class CompanyPledgeSnapshotProgress:
    """The persisted snapshot date selected for subsequent pledge pages."""

    day: date


@dataclass(frozen=True, slots=True)
class CompanyAnnualIncomeDownloadProgress:
    """Operating revenue records durably accepted for one request group."""

    request: CompanyAnnualIncomeRequest
    accepted_rows: int


@dataclass(frozen=True, slots=True)
class CompanyDocumentDownloadTarget:
    """Public identifiers sufficient to locate an announcement in monitoring."""

    code: str
    source: str
    official_id: str


@dataclass(frozen=True, slots=True)
class CompanyDownloadOperation:
    """The source task selected for execution, before inspecting its outcome."""

    family: CompanySyncFamily
    kind: Literal[
        "pledge_snapshot", "structured_page", "announcement_page", "announcement_recover",
        "document_download", "document_extract", "annual_income", "financial_directory",
    ]
    target: (
        StructuredCompanyQuery | DisclosurePartition | CompanyDocumentDownloadTarget | CompanyAnnualIncomeRequest | CompanyFinancialReportRequest | None
    ) = None
    route: DocumentRoute | None = None


@dataclass(frozen=True, slots=True)
class CompanyRawCapacityProgress:
    """Space observed between tasks with no outstanding document reservations."""

    used_bytes: int
    capacity_bytes: int
    analysis_reserve_bytes: int
    free_bytes: int
    free_reserve_bytes: int
    maximum_document_bytes: int
    metadata_bytes: int

    @property
    def download_bytes(self) -> int:
        return max(0, self.capacity_bytes - self.analysis_reserve_bytes - self.used_bytes)

    @property
    def physical_bytes(self) -> int:
        return max(0, self.free_bytes - self.free_reserve_bytes)


@dataclass(frozen=True, slots=True)
class CompanyRawCapacitySnapshot:
    used_bytes: int
    held_bytes: int
    analysis_held_bytes: int
    requested_bytes: int
    capacity_bytes: int
    analysis_reserve_bytes: int
    free_bytes: int
    free_reserve_bytes: int
    analysis: bool
    limit: Literal["total_capacity", "download_headroom", "physical_space"]


@dataclass(frozen=True, slots=True)
class CompanyDownloadIssue:
    """A reported source task that requires a new route, deferral or stopping its family."""

    operation: CompanyDownloadOperation
    code: str
    material_accepted: bool
    action: Literal["split", "retry", "defer", "skip", "stop"]
    retry_at: datetime | None = None
    capacity: CompanyRawCapacitySnapshot | None = None


CompanySourceDownloadProgress = (
    CompanyStructuredDownloadProgress | CompanyDisclosureDownloadProgress
    | CompanyDocumentDownloadProgress | CompanyPledgeSnapshotProgress | CompanyUnusedReportProgress
    | CompanyAnnualIncomeDownloadProgress | CompanyDownloadOperation | CompanyDownloadIssue
)


@dataclass(frozen=True,slots=True)
class CompanySyncRoundScope:
    codes:tuple[str,...]
    cutoff:datetime
    families:tuple[CompanySyncFamily,...]=COMPANY_SYNC_FAMILIES

    def __post_init__(self)->None:
        if (not self.codes or len(self.codes)>12000 or self.codes!=tuple(sorted(set(self.codes))) or self.cutoff.utcoffset() is None
            or not self.families or self.families!=tuple(family for family in CompanySyncFamily if family in self.families)):
            raise ValueError("company_sync_scope_invalid")
        for code in self.codes:
            if not code.isascii() or len(code)!=6 or not code.isdigit():
                raise ValueError("company_sync_scope_invalid")
            EvidenceMarket(code)
        object.__setattr__(self,"cutoff",self.cutoff.astimezone(ZoneInfo("Asia/Shanghai")))

    @property
    def identity(self)->str:
        return CanonicalDigest((self.codes,self.cutoff,self.families))


@dataclass(frozen=True,slots=True)
class CompanySyncPhasePlan:
    family:CompanySyncFamily
    request_hash:str
    qualification_gaps:tuple[str,...]=()
    refresh_on_input_change:bool=False

    def __post_init__(self)->None:
        if len(self.request_hash)!=64 or any(char not in "0123456789abcdef" for char in self.request_hash) or type(self.refresh_on_input_change) is not bool:
            raise ValueError("company_sync_plan_identity_invalid")
        _gaps(self.qualification_gaps)


@dataclass(frozen=True,slots=True)
class CompanySyncBudget:
    max_steps:int | None
    max_source_calls:int | None
    steps_per_family:int | None
    deadline:float

    def __post_init__(self)->None:
        if ((self.max_steps is not None and (type(self.max_steps) is not int or not 1 <= self.max_steps <= 4096))
            or (self.max_source_calls is not None and (type(self.max_source_calls) is not int or not 0 <= self.max_source_calls <= 2048))
            or (self.steps_per_family is not None and (type(self.steps_per_family) is not int or not 1 <= self.steps_per_family <= 256))
            or not (isfinite(self.deadline) or self.deadline == float("inf"))):
            raise ValueError("company_sync_budget_invalid")


@dataclass(frozen=True,slots=True)
class CompanySyncPhaseState:
    identity:str
    source_required:bool
    local_input_verified:bool=False
    ratio_cursor: StructuredCompanyQuery | None = None

    def __post_init__(self)->None:
        if (len(self.identity)!=64 or type(self.source_required) is not bool or type(self.local_input_verified) is not bool
            or self.source_required and self.local_input_verified
            or self.ratio_cursor is not None and (not self.source_required or self.ratio_cursor.component not in {"pledge", "unlock"})):
            raise ValueError("company_sync_phase_state_invalid")


@dataclass(frozen=True,slots=True)
class CompanySyncStepResult:
    processed_scope_complete:bool
    can_continue:bool
    accepted_inputs:int|None=0
    source_calls:int=0
    changed_codes:tuple[str,...]=()
    gaps:tuple[str,...]=()
    pending_count:int|None=None
    failure:str|None=None
    deferred:bool=False
    retry_after_seconds:float|None=None

    def __post_init__(self)->None:
        if (any(type(flag) is not bool for flag in (self.processed_scope_complete,self.can_continue,self.deferred))
            or self.deferred and not self.can_continue
            or self.retry_after_seconds is not None and (
                not self.deferred or not isfinite(self.retry_after_seconds) or self.retry_after_seconds < 0)
            or self.processed_scope_complete and self.can_continue
            or self.accepted_inputs is not None and (type(self.accepted_inputs) is not int or self.accepted_inputs<0)
            or type(self.source_calls) is not int or not 0<=self.source_calls<=2048
            or self.pending_count is not None and (type(self.pending_count) is not int or self.pending_count<0)
            or self.changed_codes!=tuple(sorted(set(self.changed_codes)))
            or self.failure is not None and (not self.failure or len(self.failure)>160)):
            raise ValueError("company_sync_step_result_invalid")
        _gaps(self.gaps)

    @property
    def business_complete(self)->bool:
        return self.processed_scope_complete and not self.gaps and self.pending_count==0 and self.failure is None


@dataclass(frozen=True,slots=True)
class CompanySyncFamilyResult:
    """Reservations include observed, still unresolved and independently replaced attempts."""
    family:CompanySyncFamily
    steps:int
    accepted_inputs:int|None
    source_calls:int|None
    result:CompanySyncStepResult
    unknown_attempts:int|None=0
    replaced_attempts: int = 0

    def __post_init__(self)->None:
        if (type(self.steps) is not int or self.steps < 0
            or self.accepted_inputs is not None and (type(self.accepted_inputs) is not int or self.accepted_inputs < 0)
            or self.source_calls is not None and (type(self.source_calls) is not int or self.source_calls < 0)
            or self.unknown_attempts is not None and (type(self.unknown_attempts) is not int or self.unknown_attempts < 0)
            or type(self.replaced_attempts) is not int or self.replaced_attempts < 0
            or self.source_calls is not None and (self.unknown_attempts or 0) + self.replaced_attempts > self.source_calls):
            raise ValueError("company_sync_family_counts_invalid")

    @property
    def work_gap(self) -> str | None:
        """Keep field and annual proof counts distinct from actionable work."""
        step = self.result
        for gap in step.gaps:
            if gap not in _EVIDENCE_GAPS[self.family]:
                return gap
        if step.pending_count is None:
            return "inventory_not_checked"
        proof_count = self.family in (CompanySyncFamily.FIELDS, CompanySyncFamily.ANNUAL_INCOME) and bool(step.gaps)
        if step.pending_count and not proof_count:
            return "pending"
        if not step.processed_scope_complete:
            return "incomplete"
        return None


CompanySyncPauseReason = Literal["deadline", "step_limit", "request_limit", "source_window"]


@dataclass(frozen=True, slots=True)
class CompanyDocumentGaps:
    """Outstanding revisions and issuers after reconciling the current source window."""

    download_pending: int
    extraction_pending: int
    financial_unverified_codes: tuple[str, ...]
    financial_unmatched_codes: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class CompanyLatestSnapshot:
    """Current supplier batches and formally readable evidence at the requested cutoff."""

    requested_cutoff: datetime
    financial_observed_stocks: int
    financial_published_stocks: int
    financial_missing_values: int
    pledge: CompanyStructuredDownloadProgress | None
    unlock: CompanyStructuredDownloadProgress | None
    announcement_complete: bool
    ready: bool
    financial_conflict_codes: tuple[str, ...] = ()
    financial_skipped_rows: int = 0
    document_gaps: CompanyDocumentGaps | None = None

    @property
    def financial_conflict_stocks(self) -> int:
        return len(self.financial_conflict_codes)


@dataclass(frozen=True,slots=True)
class CompanySyncRoundResult:
    round_id:str
    scope:CompanySyncRoundScope
    families:tuple[CompanySyncFamilyResult,...]
    cancelled:bool
    budget_exhausted:bool
    publication_hash:str
    pause_reason: CompanySyncPauseReason | None = None
    latest: CompanyLatestSnapshot | None = None
    inputs_settled: bool = False

    def __post_init__(self)->None:
        families=tuple(item.family for item in self.families)
        if (families != tuple(family for family in CompanySyncFamily if family in families)
            or type(self.cancelled) is not bool or type(self.budget_exhausted) is not bool
            or type(self.inputs_settled) is not bool
            or self.pause_reason is not None and (self.cancelled or not self.budget_exhausted)):
            raise ValueError("company_sync_round_result_invalid")

    @property
    def processing_complete(self)->bool:
        return (not self.cancelled and tuple(item.family for item in self.families)==self.scope.families
                and all(not item.result.can_continue for item in self.families))

    @property
    def business_complete(self)->bool:
        return self.scope.families == COMPANY_SYNC_FAMILIES and self.processing_complete and all(
            item.result.business_complete for item in self.families)

    @property
    def needs_retry(self)->bool:
        return self.retry_reason is not None

    @property
    def partial_evidence(self) -> bool:
        return not self.needs_retry and not self.business_complete

    @property
    def retry_reason(self) -> str | None:
        """Return the actionable stop reason, independently of evidence quality."""
        if self.cancelled:
            return "task:cancelled"
        if self.budget_exhausted:
            return "company_round_budget_exhausted"
        for item in self.families:
            if item.result.failure is not None:
                return f"{item.family.value}:{item.result.failure}"
            if item.unknown_attempts != 0 or item.source_calls is None:
                return f"{item.family.value}:source_attempt_unconfirmed"
            if item.accepted_inputs is None:
                return f"{item.family.value}:accepted_input_count_unconfirmed"
            if item.result.retry_after_seconds is not None and "announcement_retry_pending" in item.result.gaps:
                return f"{item.family.value}:announcement_retry_pending"
        # A stalled download also leaves the window and any newer cutoff pending.
        for item in self.families:
            if "company_raw_capacity_unavailable" in item.result.gaps:
                return f"{item.family.value}:company_raw_capacity_unavailable"
        latest = self.latest
        if latest is not None:
            if self.scope.cutoff != latest.requested_cutoff:
                return "latest_requested_cutoff_pending"
            if latest.financial_observed_stocks != latest.financial_published_stocks + latest.financial_conflict_stocks:
                return "latest_financial_publication_pending"
            partial_financial = bool(
                latest.financial_conflict_stocks or latest.financial_skipped_rows
                or (latest.document_gaps is not None and latest.document_gaps.financial_unverified_codes)
            )
            if latest.announcement_complete and not latest.ready and not (partial_financial and self.inputs_settled):
                return "latest_current_inputs_pending"
            if not latest.announcement_complete:
                original_missing = any(
                    "latest_announcement_original_unverified" in item.result.gaps
                    for item in self.families if item.family is CompanySyncFamily.ANNOUNCEMENTS
                )
                if not original_missing:
                    return "latest_announcement_window_pending"
                if not self.inputs_settled:
                    return "latest_announcement_original_unverified"
        for item in self.families:
            if (gap := item.work_gap) is not None:
                return f"{item.family.value}:{gap}"
        if self.scope.families != COMPANY_SYNC_FAMILIES or not self.processing_complete:
            return "company_round_incomplete"
        if not self.publication_hash:
            return "company_publication_pending"
        if not self.inputs_settled:
            return "latest_current_inputs_pending" if latest is not None else "company_round_incomplete"
        return None

    @property
    def paused(self)->bool:
        return self.cancelled or self.budget_exhausted


@dataclass(frozen=True, slots=True)
class CompanySyncResume:
    round_id: str
    scope: CompanySyncRoundScope
    plans: tuple[CompanySyncPhasePlan, ...]
    max_source_calls: int | None
    source_calls: int


def CompanySyncRequestHash(method: str, url: str, body: bytes | None = None) -> str:
    return CanonicalDigest((method, url, hashlib.sha256(body).hexdigest() if body is not None else None))


def CompanySyncRoundIdentity(scope: CompanySyncRoundScope, plans: tuple[CompanySyncPhasePlan, ...]) -> str:
    """Bind frozen source plans while allowing local proof rules to advance."""
    return CanonicalDigest((scope, tuple((plan.family, plan.request_hash) for plan in plans
        if not plan.refresh_on_input_change or plan.family is not CompanySyncFamily.FIELDS)))


def CompanyFinancialRequestIdentity(query: StructuredCompanyQuery, publication_scope: str) -> str:
    return CanonicalDigest((query, publication_scope))


def CompanyFinancialCursorIdentity(query: StructuredCompanyQuery, cursor: StructuredCompanyQuery | None) -> str:
    return CanonicalDigest((query, cursor))


class CompanySourceCancelled(OSError):
    """A source operation explicitly stopped before or during external I/O."""


class CompanySourceBudgetError(RuntimeError):
    """The fixed round has no remaining physical HTTP allowance."""


class UnconfirmedDirectoryRequestError(RuntimeError):
    """An earlier frozen round already reserved this unconfirmed directory request."""


class CompanySyncRoundRebuildBlocked(RuntimeError):
    """The earlier source scope is still needed to reconcile the request ledger."""

    category = "CompanySyncRebuildActiveRound"


class CompanySyncInterrupted(InterruptedError):
    """An explicit coordinator cancellation/deadline check stopped this step."""


def _gaps(values:tuple[str,...])->None:
    if len(values)>64 or len(set(values))!=len(values) or any(not value or len(value)>160 for value in values):
        raise ValueError("company_sync_gaps_invalid")
