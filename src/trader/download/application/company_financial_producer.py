"""One durable coordinator step per financial page, then pure publication."""

from collections.abc import Callable
from datetime import datetime, timedelta
from typing import Literal, Protocol
from zoneinfo import ZoneInfo

from trader.download.application.company_source_ports import CompanyFinancialObservationSourcePort
from trader.download.domain.company_evidence import CompanyLatestFinancialQuery, StructuredCompanyQuery
from trader.download.domain.company_source_records import CompanyFinancialSourcePage
from trader.download.domain.company_sync import (
    CompanyDownloadOperation,
    CompanyFinancialCursorIdentity,
    CompanyFinancialRequestIdentity,
    CompanySourceDownloadProgress,
    CompanyStructuredDownloadProgress,
    CompanySyncFamily,
    CompanySyncInterrupted,
    CompanySyncPhasePlan,
    CompanySyncPhaseState,
    CompanySyncRoundScope,
    CompanySyncStepResult,
)


def BuildCompanyFinancialRoundQuery(cutoff: datetime) -> StructuredCompanyQuery:
    """Build the standard financial batch window for a Shanghai market cutoff."""
    if cutoff.utcoffset() is None:
        raise ValueError("company_round_cutoff_timezone_required")
    day = cutoff.astimezone(ZoneInfo("Asia/Shanghai")).date()
    return StructuredCompanyQuery("financial", day - timedelta(days=365), day)


def ResolveCompanyFinancialScoringQuery(
    cutoff: datetime, plan: CompanySyncPhasePlan | None = None,
) -> StructuredCompanyQuery:
    """Reopen the frozen source contract, or select the report-ordered market for a new round."""
    window = BuildCompanyFinancialRoundQuery(cutoff)
    latest = CompanyLatestFinancialQuery("financial", window.start, window.end)
    if plan is None:
        return latest
    if plan.family is CompanySyncFamily.FINANCIAL:
        for query in (latest, window):
            if CompanyFinancialRequestIdentity(query, "observations") == plan.request_hash:
                return query
    raise ValueError("company_financial_source_plan_unknown")


class CompanyFinancialInputIndexPort(Protocol):
    def cursor(self, query: StructuredCompanyQuery, codes: tuple[str, ...], cutoff: datetime) -> StructuredCompanyQuery | None: ...
    def replan_financial_group(
        self,
        cursor: CompanyLatestFinancialQuery,
        codes: tuple[str, ...],
        cutoff: datetime,
        eligible_codes: tuple[str, ...],
    ) -> bool: ...
    def accept(self, query: StructuredCompanyQuery, page: CompanyFinancialSourcePage, codes: tuple[str, ...], cutoff: datetime, *, eligible_codes: tuple[str, ...] | None = None) -> int: ...
    def normalize(self, query: StructuredCompanyQuery, codes: tuple[str, ...], cutoff: datetime) -> tuple[str, ...]: ...
    def publish_normalized(self, query: StructuredCompanyQuery, codes: tuple[str, ...], cutoff: datetime) -> tuple[str, ...]: ...


class CompanyFinancialProducer:
    def __init__(
        self, index: CompanyFinancialInputIndexPort, source: CompanyFinancialObservationSourcePort, query: StructuredCompanyQuery, *,
        qualification_gaps: tuple[str, ...],
        publication_scope: Literal["observations", "isolated_candidate"] = "observations",
        current_codes: tuple[str, ...] | None = None,
        observe_download: Callable[[CompanySourceDownloadProgress], None] | None = None,
        publish_scoring: Callable[[CompanySyncRoundScope], None] | None = None,
    ) -> None:
        if query.component != "financial" or query.page != 1:
            raise ValueError("company_financial_producer_query_invalid")
        if publication_scope not in {"observations", "isolated_candidate"}:
            raise ValueError("company_financial_publication_scope_invalid")
        self._index, self._source, self._query, self._publication_scope = index, source, query, publication_scope
        self._current_codes = current_codes
        self._observe_download = observe_download
        self._publish_scoring = publish_scoring
        self._plan = CompanySyncPhasePlan(CompanySyncFamily.FINANCIAL, CompanyFinancialRequestIdentity(query, publication_scope), qualification_gaps)

    @property
    def plan(self) -> CompanySyncPhasePlan:
        return self._plan

    def _pending_group_change(
        self, cursor: StructuredCompanyQuery | None,
    ) -> tuple[CompanyLatestFinancialQuery, tuple[str, ...]] | None:
        if (
            isinstance(cursor, CompanyLatestFinancialQuery)
            and self._current_codes is not None
            and any(code not in self._current_codes for code in cursor.securities)
        ):
            return cursor, self._current_codes
        return None

    def state(self, scope: CompanySyncRoundScope) -> CompanySyncPhaseState:
        today = scope.cutoff.astimezone(ZoneInfo("Asia/Shanghai")).date()
        if self._query.start < today - timedelta(days=365) or self._query.end > today:
            raise ValueError("company_round_window_invalid")
        cursor = self._index.cursor(self._query, scope.codes, scope.cutoff)
        # Preserve the cursor identity until the journal reconciles any old
        # request. Replanning is a separate local step and cannot reserve HTTP.
        needs_source = cursor is not None and self._current_codes != () and self._pending_group_change(cursor) is None
        return CompanySyncPhaseState(CompanyFinancialCursorIdentity(self._query, cursor), needs_source)

    def advance(self, scope: CompanySyncRoundScope, *, cancel_requested: Callable[[], bool], deadline: float) -> CompanySyncStepResult:
        if self._current_codes == ():
            return CompanySyncStepResult(True, False, gaps=("population_members_became_ineligible",), pending_count=None)
        cursor = self._index.cursor(self._query, scope.codes, scope.cutoff)
        if cursor is not None:
            if (change := self._pending_group_change(cursor)) is not None:
                exact, eligible = change
                if exact.page > 1:
                    reason = "company_financial_exact_partial_ineligible"
                elif self._index.replan_financial_group(exact, scope.codes, scope.cutoff, eligible):
                    return CompanySyncStepResult(False, True, gaps=("population_members_became_ineligible",))
                else:
                    reason = "company_financial_exact_no_eligible_witness"
                return CompanySyncStepResult(False, False, gaps=(reason,), failure=reason)
            if self._observe_download is not None:
                self._observe_download(CompanyDownloadOperation(CompanySyncFamily.FINANCIAL, "structured_page", cursor))
            page = self._source.financial_observations(cursor, observed_at=scope.cutoff)
            # Accept even when a deadline arrives after the response. If the
            # material owner refuses cancellation, the intent stays unknown.
            try:
                accepted = self._index.accept(cursor, page, scope.codes, scope.cutoff, eligible_codes=self._current_codes)
            except InterruptedError as exc:
                if str(exc) != "company_round_cancelled" or not cancel_requested():
                    raise
                raise CompanySyncInterrupted("company_financial_accept_cancelled") from exc
            if self._observe_download is not None and not isinstance(cursor, CompanyLatestFinancialQuery):
                self._observe_download(CompanyStructuredDownloadProgress(
                    family=CompanySyncFamily.FINANCIAL,
                    accepted_pages=page.page,
                    expected_pages=page.pages,
                    accepted_rows=cursor.received_rows + page.raw_count,
                    expected_rows=page.total,
                ))
            return CompanySyncStepResult(False, True, accepted_inputs=accepted, source_calls=1)
        if self._publication_scope == "observations":
            if self._publish_scoring is not None:
                self._publish_scoring(scope)
            return CompanySyncStepResult(True, False, pending_count=0)
        try:
            self._index.normalize(self._query, scope.codes, scope.cutoff)
        except ValueError as exc:
            if str(exc) == "company_normalization_field_rules_changed":
                return CompanySyncStepResult(False, True, gaps=("field_rules_revalidation_required",), deferred=True)
            if str(exc) != "company_normalization_revision_unproven":
                raise
            return CompanySyncStepResult(False, False, gaps=("issuer_revision_unproven",), failure="issuer_revision_unproven")
        changed = self._index.publish_normalized(self._query, scope.codes, scope.cutoff)
        return CompanySyncStepResult(True, False, changed_codes=changed, pending_count=0)


__all__ = ["BuildCompanyFinancialRoundQuery", "ResolveCompanyFinancialScoringQuery", "CompanyFinancialInputIndexPort", "CompanyFinancialProducer"]
