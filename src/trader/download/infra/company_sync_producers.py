"""Bounded current-source producers; unavailable coverage never clears old facts."""

import hashlib
import re
from collections.abc import Callable, Iterator
from contextlib import AbstractContextManager, ExitStack, contextmanager
from dataclasses import dataclass, replace
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Literal

from trader.download.application.company_failures import (
    CNINFO_DOCUMENT_REJECTION_LIMIT,
    COMPANY_DIRECTORY_TIMEOUTS,
    CompanyFailureCode,
)
from trader.download.application.company_source_ports import (
    CompanyOfficialDocumentSourcePort,
    CompanyRatioSourcePort,
)
from trader.download.application.company_sync import (
    COMPANY_MAX_IDLE_RETRY_SECONDS,
    CompanyDirectoryResponseReceipt,
    CompanyDocumentRequestIntent,
)
from trader.download.domain.company_document_demand import IsCompanyResearchNotice
from trader.download.domain.company_event_extraction import CompanyDocumentNeedsReview, CompanyDocumentRiskRelevant
from trader.download.domain.company_evidence import (
    COMPANY_DOCUMENT_OCR_REQUIRED,
    CompanyDocumentExtraction,
    CompanyDocumentFailure,
    CompanyDocumentPolicies,
    CompanyDocumentRouteForFailure,
    CompanyInputValidationFailure,
    CompanySourceFailure,
    CompanySyncConfiguration,
    Disclosure,
    DisclosureCoverageMismatchError,
    DisclosurePartition,
    DocumentRetry,
    DocumentRoute,
    EvidenceMarket,
    IsTransientCompanyDocumentFailure,
    StructuredCompanyQuery,
)
from trader.download.domain.company_pledge import (
    IsCompanyPledgePublicationVisible,
    IsCompanyPledgeRevision,
    IsCompanyPledgeSummaryNotice,
)
from trader.download.domain.company_source_records import CompanyFinancialSourceObservation
from trader.download.domain.company_sync import (
    CompanyDisclosureDownloadProgress,
    CompanyDocumentDownloadProgress,
    CompanyDocumentDownloadTarget,
    CompanyDocumentGaps,
    CompanyDownloadIssue,
    CompanyDownloadOperation,
    CompanyPledgeSnapshotProgress,
    CompanySourceCancelled,
    CompanySourceDownloadProgress,
    CompanyStructuredDownloadProgress,
    CompanySyncFamily,
    CompanySyncInterrupted,
    CompanySyncPhasePlan,
    CompanySyncPhaseState,
    CompanySyncRequestHash,
    CompanySyncRoundScope,
    CompanySyncStepResult,
    CompanyUnusedReportProgress,
    UnconfirmedDirectoryRequestError,
)
from trader.download.domain.company_unlock_notice import (
    IsCompanyUnlockListingNotice,
    IsCompanyUnlockListingRevision,
    IsCompanyUnlockScheduleNotice,
)
from trader.download.domain.download_failure import DownloadValidationFailure
from trader.download.infra.company_announcement_preparation import IsCompanyAnnouncementDirectoryComplete
from trader.download.infra.company_disclosure_queries import DISCLOSURE_PAGE_DRIFT
from trader.download.infra.company_disclosure_source import CNINFO_DOCUMENT_PREFIX, DecodeCninfoDirectoryResponse
from trader.download.infra.company_fact_inputs import DecodeCompanyDisclosure
from trader.download.infra.company_facts_protocol import EncodeCompanyTime
from trader.download.infra.company_field_publication import CompanyFieldProofRulesHash
from trader.download.infra.company_field_recovery import (
    ReadCompanyFieldRecovery,
    ReadRequiredCompanyMaterialDependencies,
)
from trader.download.infra.company_financial_document_work import (
    CompanyFinancialDirectoryLookup,
    CompanyFinancialDocumentWork,
)
from trader.download.infra.company_financial_input_use import (
    CompanyFinancialOnlyReportPeriod,
    ReadUnusedCompanyFinancialInputs,
    ReadUnusedCompanyFinancialTargets,
)
from trader.download.infra.company_material_index import SQLiteCompanyMaterialIndex
from trader.download.infra.company_raw_files import CompanyRawCapacityError
from trader.download.infra.company_sync_inputs import SQLiteCompanySyncInputs
from trader.download.infra.company_sync_io import CompanySyncIoBudget
from trader.infra.http_contracts import HttpResponse
from trader.infra.serialization.canonical_codec import CanonicalDigest
from trader.infra.sqlite_connection import SQLiteConnection, SQLiteConnectionOptions, SQLiteSession, SQLiteTransaction
from trader.infra.sqlite_policy import SQLiteIoPolicy

_REQUIRED_MATERIAL_LIMIT = 120_000


class CompanyRatioProducer:
    def __init__(
        self,
        inputs: SQLiteCompanySyncInputs,
        source: CompanyRatioSourcePort,
        query: StructuredCompanyQuery,
        *,
        current_codes: tuple[str, ...] | None = None,
        observe_download: Callable[[CompanySourceDownloadProgress], None] | None = None,
    ) -> None:
        if query.component not in {"pledge", "unlock"}:
            raise ValueError("company_ratio_producer_component_invalid")
        self._inputs, self._source, self._query = inputs, source, query
        self._current_codes = current_codes
        self._observe_download = observe_download
        self._plan = CompanySyncPhasePlan(CompanySyncFamily(query.component), CanonicalDigest(query), (
            f"{query.component}_total_share_denominator_unverified", f"{query.component}_population_coverage_unverified",
        ))

    @property
    def plan(self) -> CompanySyncPhasePlan:
        return self._plan

    def state(self, scope: CompanySyncRoundScope) -> CompanySyncPhaseState:
        day = self._inputs.pledge_day(scope.identity) if self._query.component == "pledge" else None
        if self._query.component == "pledge" and day is None:
            return CompanySyncPhaseState(CanonicalDigest("pledge_snapshot_day"), self._current_codes != ())
        query = replace(self._query, start=day, end=day) if day is not None else self._query
        cursor = self._inputs.ratio_cursor(scope.identity, query, scope.cutoff)
        required = cursor is not None and self._current_codes != ()
        return CompanySyncPhaseState(CanonicalDigest((query, cursor)), required, ratio_cursor=cursor if required else None)

    def advance(self, scope: CompanySyncRoundScope, *, cancel_requested: Callable[[], bool], deadline: float) -> CompanySyncStepResult:
        if self._current_codes == ():
            return CompanySyncStepResult(True, False, gaps=("population_members_became_ineligible",), pending_count=None)
        day = self._inputs.pledge_day(scope.identity) if self._query.component == "pledge" else None
        if self._query.component == "pledge" and day is None:
            if self._observe_download is not None:
                self._observe_download(CompanyDownloadOperation(self._plan.family, "pledge_snapshot", self._query))
            day = self._source.pledge_day(scope.cutoff)
            self._inputs.freeze_pledge_day(scope.identity, day, scope.cutoff)
            if self._observe_download is not None:
                self._observe_download(CompanyPledgeSnapshotProgress(day))
            return CompanySyncStepResult(False, True, accepted_inputs=1, source_calls=1)
        query = replace(self._query, start=day, end=day) if day is not None else self._query
        cursor = self._inputs.ratio_cursor(scope.identity, query, scope.cutoff)
        if cursor is not None:
            if self._observe_download is not None:
                self._observe_download(CompanyDownloadOperation(self._plan.family, "structured_page", cursor))
            page = self._source.fetch(cursor, observed_at=scope.cutoff)
            self._inputs.accept_ratios(scope.identity, cursor, page, scope.cutoff, eligible_codes=self._current_codes)
            if self._observe_download is not None:
                self._observe_download(CompanyStructuredDownloadProgress(
                    family=self._plan.family,
                    accepted_pages=page.page,
                    expected_pages=page.pages,
                    accepted_rows=cursor.received_rows + page.row_count,
                    expected_rows=page.total,
                ))
            return CompanySyncStepResult(False, True, accepted_inputs=len(page.ratios), source_calls=1)
        # These decoded values lack a proven total-share denominator and
        # absence/coverage contract. Retain them as observations, not facts.
        return CompanySyncStepResult(True, False, pending_count=0)


@dataclass(frozen=True, slots=True)
class _RequiredDocument:
    disclosure: Disclosure
    body_hash: bytes
    payload_hash: bytes
    for_recommendation: bool
    retained: bool = False


@dataclass(frozen=True, slots=True)
class _NewDocument:
    disclosure: Disclosure
    before_partition: DisclosurePartition | None


class CompanyAnnouncementProducer:
    def __init__(self, inputs: SQLiteCompanySyncInputs, material: SQLiteCompanyMaterialIndex,
        source: CompanyOfficialDocumentSourcePort, scope: CompanySyncRoundScope, *, sqlite_policy: SQLiteIoPolicy, extraction_hash: bytes,
        io_budget: CompanySyncIoBudget | None = None, current_codes: tuple[str, ...] | None = None,
        configuration: CompanySyncConfiguration | None = None, policies: CompanyDocumentPolicies | None = None,
        wall_clock: Callable[[], datetime] | None = None,
        observe_download: Callable[[CompanySourceDownloadProgress], None] | None = None,
        latest_only: bool = False,
        financial_documents: CompanyFinancialDocumentWork | None = None,
        defer_research: bool = False,
    ) -> None:
        self._inputs, self._material, self._source, self._sqlite_policy = inputs, material, source, sqlite_policy
        self._extraction_hash = extraction_hash
        self._current_codes = scope.codes if current_codes is None else current_codes
        self._io_budget = io_budget
        self._configuration, self._policies, self._wall_clock = configuration, policies, wall_clock
        self._next_retry: datetime | None = None
        self._document_rejections = 0
        self._downloads_resume_at: datetime | None = None
        self._observe_download = observe_download
        self._latest_only = latest_only
        self._defer_research = latest_only and defer_research
        self._research_deferred = False
        self._financial_documents = financial_documents
        self._latest_windows: tuple[DisclosurePartition, ...] = ()
        self._blocked_directories: set[DisclosurePartition] = set()
        self._latest_coverage_recorded = False
        self._unread_latest_document = False
        self._downloads_pending: set[tuple[str, str, str]] = set()
        self._extractions_pending: set[tuple[str, str, str]] = set()
        markets = tuple(sorted({EvidenceMarket(code) for code in scope.codes}))
        self._partitions = tuple(DisclosurePartition(market, start, end)
            for start, end in ((scope.cutoff.date(), scope.cutoff.date()),
                (scope.cutoff.date() - timedelta(days=365), scope.cutoff.date() - timedelta(days=1)))
            for market in markets)
        self._plan = CompanySyncPhasePlan(CompanySyncFamily.ANNOUNCEMENTS, CanonicalDigest((self._partitions, policies, extraction_hash.hex())), (
            "persistent_risk_initial_state_unverified", "issuer_revision_relationship_unverified",
        ))

    @contextmanager
    def _session(self, path: Path) -> Iterator[SQLiteConnection]:
        if self._io_budget is not None:
            with self._io_budget.session(path, SQLiteConnectionOptions(read_only=True), sqlite_policy=self._sqlite_policy) as connection:
                yield connection
        else:
            with SQLiteSession(path, SQLiteConnectionOptions(read_only=True), sqlite_policy=self._sqlite_policy) as connection:
                yield connection

    @property
    def plan(self) -> CompanySyncPhasePlan:
        return self._plan

    def _emit_download(self, progress: CompanySourceDownloadProgress) -> None:
        if self._observe_download is not None:
            self._observe_download(progress)

    def freeze_latest_window(self, scope: CompanySyncRoundScope) -> None:
        if self._latest_only and not self._latest_windows:
            markets = tuple(sorted({EvidenceMarket(code) for code in scope.codes}))
            self._latest_windows = self._inputs.freeze_latest_announcement_windows(scope.identity, scope.cutoff, markets)

    def prepare_latest_coverage(self, scope: CompanySyncRoundScope) -> None:
        if not self._latest_only:
            return
        self.freeze_latest_window(scope)
        if not self._initialized(scope):
            for window in self._latest_windows:
                self._material.recheck_prior_intraday((window.market,), scope.cutoff, since=window.start)

    def latest_inputs_complete(self, scope: CompanySyncRoundScope) -> bool:
        return (self.latest_inputs_settled(scope) and not self._unread_latest_document
                and not self._skipped_document and not self._missing_financial())

    def _missing_financial(self) -> bool:
        return self._financial_documents is not None and self._financial_documents.unavailable

    @property
    def _skipped_document(self) -> bool:
        return bool(self._downloads_pending or self._extractions_pending)

    def document_gaps(self) -> CompanyDocumentGaps:
        """Report only the revisions seen during the final inventory pass."""
        return CompanyDocumentGaps(
            len(self._downloads_pending),
            len(self._extractions_pending),
            self._financial_documents.unverified_codes if self._financial_documents is not None else (),
            self._financial_documents.unmatched_originals if self._financial_documents is not None else (),
        )

    def _original_gaps(self) -> tuple[str, ...]:
        gaps = []
        if self._latest_only and (self._unread_latest_document or self._skipped_document):
            gaps.append("latest_announcement_original_unverified")
        if self._missing_financial():
            gaps.append("financial_original_unverified")
        return tuple(gaps)

    def settled_evidence(self, scope: CompanySyncRoundScope) -> tuple[str, ...] | None:
        """Recount dispatchable work and verify the actual window before reporting zero tasks."""
        if self._configuration is None or self._policies is None or self._wall_clock is None:
            if self._material.pending_registered_documents(self._current_codes, scope.cutoff):
                return None
            with self._session(self._material.path) as connection:
                if ReadRequiredCompanyMaterialDependencies(connection, self._extraction_hash):
                    return None
        if self._latest_only:
            if not self.latest_inputs_settled(scope):
                return None
        else:
            if not self._initialized(scope) or self._work(scope) is not None or self._next_retry is not None:
                return None
            with self._session(self._material.path) as connection, SQLiteTransaction(connection):
                for window in self._partitions:
                    if not IsCompanyAnnouncementDirectoryComplete(connection, window, scope.cutoff):
                        return None
        if self._unread_latest_document or (self._financial_documents is not None and self._financial_documents.blocked):
            return None
        gaps = self._original_gaps()
        if self._research_deferred:
            return (*gaps, "research_material_deferred")
        return gaps

    def latest_inputs_settled(self, scope: CompanySyncRoundScope, *, handoff: bool = False) -> bool:
        """Only a successor can take over ordinary body retries from a closed directory."""
        if not self._latest_only or not self._initialized(scope):
            return False
        self.freeze_latest_window(scope)
        if self._work(scope, handoff=handoff) is not None or self._next_retry is not None:
            return False
        with self._session(self._material.path) as connection, SQLiteTransaction(connection):
            for window in self._latest_windows:
                if not IsCompanyAnnouncementDirectoryComplete(connection, window, scope.cutoff):
                    return False
        if not self._latest_coverage_recorded:
            for window in self._latest_windows:
                self._inputs.complete_task(scope.identity, f"latest_announcement_checked:{window.market}",
                    scope.cutoff.isoformat(), 0, CanonicalDigest((window.market, scope.cutoff)))
            self._latest_coverage_recorded = True
        return True

    def _initialized(self, scope: CompanySyncRoundScope) -> bool:
        task = "initialize_latest" if self._latest_only else "initialize"
        return self._inputs.task_done(scope.identity, "announcements", task)

    def _cooling(self, failure: str, retry_at: datetime, *, directory: bool = False) -> bool:
        if self._wall_clock is None:
            return False
        if retry_at <= self._wall_clock():
            return False
        if (directory or IsTransientCompanyDocumentFailure(failure)) and failure != "access_denied":
            self._next_retry = min(self._next_retry or retry_at, retry_at)
        return True

    def restore_document_cooldown(self, rejected: tuple[str, ...]) -> None:
        """Recover the last PDF rejection's existing deadline without extending it on restart."""
        if not rejected or self._wall_clock is None:
            return
        self._document_rejections = len(rejected)
        if len(rejected) < CNINFO_DOCUMENT_REJECTION_LIMIT:
            return
        with self._session(self._material.path) as connection:
            rows = connection.run(
                """SELECT d.url,r.retry_at FROM document_retries r
                   JOIN disclosures d ON d.id=r.disclosure_id AND d.record_hash=r.record_hash
                   WHERE d.source='cninfo' AND r.failure='http_555' AND r.retry_at>?
                   ORDER BY r.attempted_at DESC""",
                (self._wall_clock().isoformat(),),
            )
            for url, retry_at in rows:
                if CompanySyncRequestHash("GET", url) == rejected[0]:
                    self._downloads_resume_at = datetime.fromisoformat(retry_at)
                    break

    def _download_deferred(self, item: Disclosure) -> bool:
        if self._downloads_resume_at is None or self._wall_clock is None:
            return False
        if self._downloads_resume_at <= self._wall_clock():
            self._downloads_resume_at = None
            return False
        if not item.url.startswith(CNINFO_DOCUMENT_PREFIX) or self._source.document_ready(item):
            return False
        return self._cooling("http_555", self._downloads_resume_at)

    def _body_pending(
        self, scope: CompanySyncRoundScope, item: Disclosure, retry: DocumentRetry, *, required: bool = False,
    ) -> bool:
        """Keep an unavailable original visible without making other issuers wait for its cooldown."""
        assert self._policies is not None and self._wall_clock is not None
        if retry.failure == COMPANY_DOCUMENT_OCR_REQUIRED:
            return False
        if retry.failure.startswith("disclosure_document_ocr_") and retry.ocr_policy != self._policies.ocr_retry:
            return False
        skip = self._latest_only and not required and _can_skip_body(retry.failure)
        pending = retry.failure == "disclosure_document_ocr_timeout_exhausted"
        if not pending:
            pending = retry.retry_after > self._wall_clock() if skip else self._cooling(retry.failure, retry.retry_after)
        if not required and not pending and (skip or retry.failure == "access_denied" or not IsTransientCompanyDocumentFailure(retry.failure)):
            pending = self._inputs.task_done(scope.identity, "new_announcement_document", CanonicalDigest((item, self._policies)))
        if pending:
            if skip:
                revisions = self._downloads_pending if _download_failure(retry.failure) else self._extractions_pending
                revisions.add((item.source, item.identity, item.digest))
            else:
                self._unread_latest_document = True
        return pending

    def _partition(self, scope: CompanySyncRoundScope) -> DisclosurePartition | None:
        windows = self._latest_windows if self._latest_only else self._partitions
        parents = (parent for window in windows for parent in self._material.pending_partitions(window,
            include_left_edge=not self._latest_only and window.start < window.end))
        for parent in sorted(parents, key=lambda item: item.end, reverse=True):
            queries = self._material.disclosure_queries(parent)
            # After the last child, confirm the parent against the complete union.
            candidates: tuple[DisclosurePartition, ...]
            if queries is None:
                candidates = (parent,)
            elif queries:
                candidates = queries
            else:
                # A split may have started on a later page. Its old prefix
                # does not belong to the new, independently replayable probe.
                candidates = (replace(parent, page=1, expected_rows=None, received_rows=0),)
            for pending in candidates:
                if pending in self._blocked_directories:
                    continue
                if self._wall_clock is not None:
                    drift_retry_by = (self._wall_clock() + timedelta(seconds=self._configuration.request_interval_seconds)
                                      if self._configuration is not None else None)
                    retry = self._material.partition_retry(pending, drift_retry_by=drift_retry_by)
                    if retry is not None and self._cooling(retry.failure, retry.retry_at, directory=True):
                        continue
                if not self._inputs.task_done(scope.identity, "announcements", "ineligible_partition:" + CanonicalDigest(pending)):
                    return pending
        return None

    def _refine_partition(self, partition: DisclosurePartition, scope: CompanySyncRoundScope) -> None:
        if partition.query is None and partition.start < partition.end:
            self._material.split_partition(partition, scope.cutoff)
        else:
            # Reuse the source's board/issuer split and the material owner's
            # exact union reconciliation; never deduplicate into coverage.
            self._material.split_query(partition, self._source.split_queries(partition))

    def _directory_drift(
        self, partition: DisclosurePartition, scope: CompanySyncRoundScope, operation: CompanyDownloadOperation,
        failure: str, total: int | None,
    ) -> CompanySyncStepResult:
        if partition.query is None and self._material.disclosure_queries(partition, include_completed=True):
            # During a bounded parent reread keep the accepted child inventory
            # and let the other market run while this supplier view settles.
            recheck_at = None
            if self._wall_clock is not None and self._configuration is not None:
                recheck_at = self._wall_clock() + timedelta(seconds=self._configuration.request_interval_seconds)
                self._material.defer_partition(partition, failure, recheck_at)
            self._emit_download(CompanyDownloadIssue(operation, failure, material_accepted=False,
                                                     action="retry", retry_at=recheck_at))
        else:
            self._refine_partition(partition, scope)
            self._emit_download(CompanyDownloadIssue(operation, failure, material_accepted=False, action="split"))
            self._emit_download(CompanyDisclosureDownloadProgress(partition, "split", None, total))
        return CompanySyncStepResult(False, True, source_calls=1)

    def _document(self, scope: CompanySyncRoundScope) -> _RequiredDocument | None:
        if self._configuration is None or self._policies is None or self._wall_clock is None:
            return None
        deferred: _RequiredDocument | None = None
        with self._session(self._material.path) as connection, SQLiteTransaction(connection):
            count = connection.run("SELECT COUNT(*) FROM company_material_dependencies").require_one()[0]
            if not count:
                return None
            if count > _REQUIRED_MATERIAL_LIMIT:
                raise ValueError("company_required_material_scope_limit")
            # Only an absent original with a matching extraction can reach the
            # request below. Keep all dependencies of its issuer for reproof.
            candidates = frozenset(scope.codes).intersection(row[0] for row in connection.run("""
                SELECT DISTINCT m.code FROM company_material_dependencies m
                JOIN disclosures d ON d.id=m.disclosure_id
                JOIN document_extractions x ON x.disclosure_id=d.id AND x.record_hash=d.record_hash
                WHERE d.body_retained=0 AND length(x.payload_hash)=32"""))
            if not candidates:
                return None
            dependency_codes = tuple(sorted(candidates))
            dependencies = tuple(item for item in ReadRequiredCompanyMaterialDependencies(connection, self._extraction_hash)
                                 if item.code in candidates)
            with self._session(self._material.facts_path) as formal, SQLiteTransaction(formal):
                recoveries = ReadCompanyFieldRecovery(formal, connection, dependency_codes, scope.cutoff, self._material.raw_root, field_rule_hash=CompanyFieldProofRulesHash())
                valid = frozenset((item.code, item.source, item.evidence_id, item.record_hash, item.body_hash) for item in dependencies
                    if formal.run("SELECT 1 FROM company_input_receipt WHERE code=? AND source=? AND source_key=? AND record_hash=? AND body_hash=? AND extraction_hash=? AND outcome='valid'",
                    (item.code, item.source, item.evidence_id, item.record_hash, item.body_hash, self._extraction_hash)).fetchone() is not None)
            permitted = frozenset((item.gap.code, item.gap.evidence_id) for item in recoveries if item.action in {"download", "extract", "ocr"})
            for dependency in dependencies:
                if ((dependency.code, dependency.evidence_id) not in permitted
                    or (dependency.code, dependency.source, dependency.evidence_id, dependency.record_hash, dependency.body_hash) not in valid
                    or dependency.record_hash != dependency.current_record_hash
                    or dependency.current_body_hash not in (None, dependency.body_hash)
                    or dependency.extraction_hash != self._extraction_hash):
                    continue
                row = connection.run("""SELECT d.*,c.code,x.payload_hash FROM disclosures d
                    JOIN disclosure_codes c ON c.disclosure_id=d.id
                    JOIN document_extractions x ON x.disclosure_id=d.id AND x.record_hash=d.record_hash
                    WHERE c.code=? AND d.source=? AND d.source_key=? AND d.record_hash=? AND d.body_retained=0
                    AND d.published_at>=? AND d.published_at<=? AND (SELECT COUNT(*) FROM disclosure_codes members WHERE members.disclosure_id=d.id)=1""",
                    (dependency.code, dependency.source, dependency.evidence_id, dependency.record_hash,
                     (scope.cutoff.date() - timedelta(days=365)).isoformat(), scope.cutoff.isoformat())).fetchone()
                if row is None or not isinstance(row["payload_hash"], bytes) or len(row["payload_hash"]) != 32:
                    continue
                item = DecodeCompanyDisclosure(row)
                retry = self._material.document_retry(item, self._policies.standard)
                if retry is not None and self._body_pending(scope, item, retry, required=True):
                    continue
                required = _RequiredDocument(
                    item, dependency.body_hash, row["payload_hash"],
                    dependency.scope in {"risk", "financial", "pledge", "unlock"} or _risk_priority(item.title),
                )
                if (not self._inputs.task_done(scope.identity, "announcements", "document:" + _required_identity(required))
                    and not self._inputs.task_done(scope.identity, "announcements", "ineligible_document:" + _required_identity(required))):
                    if dependency.code in self._current_codes and self._download_deferred(item):
                        continue
                    if required.for_recommendation:
                        return required
                    if deferred is None:
                        deferred = required
        return deferred

    def _work(
        self, scope: CompanySyncRoundScope, *, handoff: bool = False,
    ) -> _RequiredDocument | _NewDocument | DisclosurePartition | CompanyFinancialDirectoryLookup | None:
        self._next_retry = None
        self._unread_latest_document = False
        self._downloads_pending.clear()
        self._extractions_pending.clear()
        self._research_deferred = False
        self.freeze_latest_window(scope)
        required = self._document(scope)
        if required is not None and required.for_recommendation:
            return required
        partition = self._partition(scope)
        turn = self._inputs.announcement_turn(scope.identity, CanonicalDigest(partition)) if partition is not None else "risk"
        if turn == "directory":
            return partition
        fresh = self._new_document(scope, priority_only=partition is not None or required is not None,
            prefer_unlock=turn == "unlock", handoff=handoff)
        if fresh is not None and turn == "risk" and _risk_priority(fresh.title):
            return _NewDocument(fresh, partition)
        financial = self._financial_material(scope)
        if financial is not None:
            return _NewDocument(financial, partition) if isinstance(financial, Disclosure) else financial
        if fresh is not None:
            return _NewDocument(fresh, partition)
        return partition if partition is not None else required

    def financial_material_pending(self, scope: CompanySyncRoundScope) -> bool:
        return self._financial_material(scope) is not None

    def _financial_material(self, scope: CompanySyncRoundScope) -> Disclosure | CompanyFinancialDirectoryLookup | None:
        if self._financial_documents is None or self._policies is None or self._wall_clock is None:
            return None
        if self._financial_documents.settled:
            return None
        policies = self._policies
        def can_process(item: Disclosure) -> bool:
            retry = self._material.document_retry(item, policies.standard)
            if retry is not None and self._body_pending(scope, item, retry):
                return False
            return not self._download_deferred(item)
        with self._session(self._material.path) as connection, SQLiteTransaction(connection), ExitStack() as sessions:
            formal: SQLiteConnection | None = None

            def publication() -> SQLiteConnection:
                nonlocal formal
                if formal is None:
                    formal = sessions.enter_context(self._session(self._material.facts_path))
                    sessions.enter_context(SQLiteTransaction(formal))
                return formal

            def unused_targets(targets: tuple[CompanyFinancialSourceObservation, ...]) -> frozenset[str]:
                return ReadUnusedCompanyFinancialTargets(
                    connection, publication(), targets, scope.cutoff, self._extraction_hash,
                    cancel_requested=self._io_budget.stopped if self._io_budget is not None else None,
                )

            def has_receipt(item: Disclosure, body: bytes) -> bool:
                return publication().run("""SELECT 1 FROM company_input_receipt r
                    JOIN company_publication p ON p.singleton=1 AND p.extraction_hash=r.extraction_hash
                    WHERE r.code=? AND r.source=? AND r.source_key=? AND r.record_hash=? AND r.body_hash=?
                    AND r.extraction_hash=? AND r.outcome='valid'
                    AND r.published_at BETWEEN ? AND p.published_at AND p.published_at<=?""",
                    (item.codes[0], item.source, item.identity, item.digest, body, self._extraction_hash,
                     EncodeCompanyTime(item.published_at), EncodeCompanyTime(scope.cutoff))).fetchone() is not None

            return self._financial_documents.next_material(
                connection, can_process, has_receipt=has_receipt, unused_targets=unused_targets,
                skip_failed_bodies=self._latest_only,
            )

    def state(self, scope: CompanySyncRoundScope) -> CompanySyncPhaseState:
        if not self._initialized(scope):
            return CompanySyncPhaseState(CanonicalDigest("initialize"), False)
        work = self._work(scope)
        if isinstance(work, CompanyFinancialDirectoryLookup):
            return CompanySyncPhaseState(work.identity, True)
        if isinstance(work, _RequiredDocument):
            payload_hash = self._source.document_payload_hash(work.disclosure)
            can_download = work.disclosure.codes[0] in self._current_codes and payload_hash is None
            return CompanySyncPhaseState(
                _required_identity(work), can_download, local_input_verified=payload_hash == work.payload_hash,
            )
        if isinstance(work, _NewDocument):
            ready = self._source.document_payload_hash(work.disclosure) is not None
            return CompanySyncPhaseState(CanonicalDigest((work.disclosure, self._policies)), not ready, local_input_verified=ready)
        if isinstance(work, DisclosurePartition):
            return CompanySyncPhaseState(CanonicalDigest(work), any(EvidenceMarket(code) == work.market for code in self._current_codes))
        return CompanySyncPhaseState(_required_identity(None), False)

    def _document_request_work(
        self, scope: CompanySyncRoundScope, intent: CompanyDocumentRequestIntent,
    ) -> _NewDocument | _RequiredDocument | None:
        """Resolve only the GET and original selected by the reserved producer state."""
        if self._policies is None:
            return None
        required = self._document(scope)
        if (required is not None and required.disclosure.codes[0] in self._current_codes
            and _required_identity(required) == intent.state_hash and CompanySyncRequestHash("GET", required.disclosure.url) == intent.request_hash):
            return required
        transfer = intent.transfer
        selector = "" if transfer is None else "AND d.source_key=? AND d.record_hash=? AND c.code=?"
        parameters = () if transfer is None else (transfer.source_key, transfer.record_hash, transfer.code)
        with self._session(self._material.path) as connection:
            rows = connection.run(f"""SELECT d.*,c.code FROM disclosures d JOIN disclosure_codes c ON c.disclosure_id=d.id
                WHERE d.source='cninfo' AND d.kind='announcement' AND d.published_at>=? AND d.published_at<=?
                {selector} AND (SELECT COUNT(*) FROM disclosure_codes count WHERE count.disclosure_id=d.id)=1""",
                ((scope.cutoff.date() - timedelta(days=365)).isoformat(), scope.cutoff.isoformat(), *parameters))
            codes = frozenset(self._current_codes).intersection(scope.codes)
            for row in rows:
                if row["code"] in codes and CompanySyncRequestHash("GET", row["url"]) == intent.request_hash:
                    item = DecodeCompanyDisclosure(row)
                    if CanonicalDigest((item, self._policies)) == intent.state_hash:
                        return _NewDocument(item, None)
                    if row["body_checked"] and row["body_retained"]:
                        already_recovered = connection.run("""SELECT x.payload_hash FROM document_extractions x
                            WHERE x.disclosure_id=? AND x.record_hash=?""", (row["id"], item.digest)).fetchone()
                        if already_recovered:
                            adopted = _RequiredDocument(item, row["body_hash"], already_recovered[0], False, retained=True)
                            if _required_identity(adopted) == intent.state_hash:
                                return adopted
        return None

    def recover_document(self, scope: CompanySyncRoundScope, intent: CompanyDocumentRequestIntent) -> CompanySyncStepResult | None:
        if intent.retry is not None or intent.unobserved_origin == intent.attempt:
            return None
        work = self._document_request_work(scope, intent)
        if work is None:
            return None
        item = work.disclosure
        transfer = intent.transfer
        try:
            if transfer is not None and (item.codes[0], item.identity, item.digest) != (transfer.code, transfer.source_key, transfer.record_hash):
                return None
            digest = transfer.payload_hash if transfer else self._source.document_payload_hash(item)
            if isinstance(work, _RequiredDocument):
                if digest is not None and digest != work.payload_hash:
                    return None
                digest = work.payload_hash
            if digest is None:
                return None
            with self._session(self._material.path) as connection:
                accepted = connection.run("""SELECT d.body_retained FROM disclosures d JOIN document_extractions x
                    ON x.disclosure_id=d.id AND x.record_hash=d.record_hash JOIN disclosure_codes c ON c.disclosure_id=d.id
                    WHERE d.source=? AND d.source_key=? AND d.record_hash=? AND c.code=? AND d.body_checked=1
                    AND length(d.body_hash)=32 AND x.payload_hash=?""",
                    (item.source, item.identity, item.digest, item.codes[0], digest)).fetchone()
            if accepted and (isinstance(work, _NewDocument) or work.retained and accepted[0]):
                if isinstance(work, _RequiredDocument):
                    if not self._material.accept_required_document(scope, item, work.body_hash, work.payload_hash):
                        return None
                    key = _required_identity(work)
                    self._inputs.complete_task(scope.identity, "announcements", "document:" + key, 1, CanonicalDigest((key, digest.hex())))
                return CompanySyncStepResult(False, True, accepted_inputs=1)
            # Only the file is available. Normal dispatch still owns extraction and acceptance.
            if transfer is not None or isinstance(work, _RequiredDocument):
                if not self._source.recover_document_transfer(item, transfer.size if transfer else None, digest):
                    return None
            return CompanySyncStepResult(False, True, accepted_inputs=0)
        except CompanySourceCancelled as exc:
            raise CompanySyncInterrupted("company_sync_document_recovery_interrupted") from exc
        except CompanyDocumentFailure:
            return None

    def verify_document(self, scope: CompanySyncRoundScope, intent: CompanyDocumentRequestIntent, *,
                        attempt_context: Callable[[CompanyDocumentRequestIntent, Callable[[], datetime]],
                            AbstractContextManager[Callable[[CompanySyncStepResult], bool] | None]]) -> bool:
        if self._wall_clock is None or self._configuration is None:
            return False
        clock = self._wall_clock
        delay = timedelta(seconds=self._configuration.document_transient_retry_seconds)
        if intent.retry is not None and clock() < intent.retry.retry_at:
            return False
        work = self._document_request_work(scope, intent)
        if work is None or intent.transfer is not None or isinstance(work, _RequiredDocument) and work.retained:
            return False
        with attempt_context(intent, lambda: clock() + delay) as finish:
            if finish is None:
                return False
            item = work.disclosure
            target = CompanyDocumentDownloadTarget(item.codes[0], item.source, item.identity)
            operation = CompanyDownloadOperation(self._plan.family, "document_download", target)
            try:
                verified = self._source.verify_document_partial(item, replace_missing=intent.unobserved_origin is not None,
                    expected_payload_hash=work.payload_hash if isinstance(work, _RequiredDocument) else None)
            except CompanyRawCapacityError as exc:
                self._emit_download(CompanyDownloadIssue(
                    operation, "company_raw_capacity_unavailable", material_accepted=False, action="stop", capacity=exc.snapshot,
                ))
                return False
            except CompanySourceCancelled as exc:
                raise CompanySyncInterrupted("company_sync_document_verification_interrupted") from exc
            except (CompanyDocumentFailure, CompanySourceFailure) as exc:
                code = CompanyFailureCode(exc)
                return finish(CompanySyncStepResult(False, False, failure=code,
                    gaps=(*self.plan.qualification_gaps, "document_verification_failed", code)))
            if not verified:
                return False
            return finish(CompanySyncStepResult(False, True, gaps=self.plan.qualification_gaps))

    def recover_directory(
        self, scope: CompanySyncRoundScope, receipt: CompanyDirectoryResponseReceipt,
    ) -> CompanySyncStepResult | None:
        if not (self._inputs.task_done(scope.identity, "announcements", "initialize")
                or self._inputs.task_done(scope.identity, "announcements", "initialize_latest")):
            return None
        restored = DecodeCninfoDirectoryResponse(
            receipt.request_body, HttpResponse(200, receipt.response_content, encoding=receipt.encoding),
            children_complete=lambda parent: self._material.disclosure_queries(parent) == (),
            issuer_probe=lambda parent: CanonicalDigest(parent) == receipt.state_hash
                and bool(self._material.disclosure_members(parent)),
        )
        if restored is None:
            return None
        partition, page = restored
        if (
            not any(window.market == partition.market and window.start <= partition.end <= window.end
                    and (window.start <= partition.start or window.start < window.end) for window in self._partitions)
            or not any(EvidenceMarket(code) == partition.market for code in self._current_codes)
        ):
            return None
        if partition.query is not None:
            # The last response was only a discovery sample. Acknowledge the request,
            # then let the material cursor select the saved child or repeat the parent check.
            return CompanySyncStepResult(False, True)
        self._emit_download(CompanyDownloadOperation(self._plan.family, "announcement_recover", partition))
        acceptance = self._material.recover_directory_page(partition, page, scope.cutoff, receipt.state_hash)
        if acceptance is None:
            return None
        if self._financial_documents is not None:
            self._financial_documents.observe_directory(page.rows, window_changed=acceptance.complete)
        if self._observe_download is not None:
            # The saved request carries the page number but only the material
            # index knows the accepted prefix of an intermediate recovered page.
            accepted_rows = page.total if acceptance.complete else len(page.rows) if partition.page == 1 else None
            self._observe_download(CompanyDisclosureDownloadProgress(
                partition, "reconciled" if acceptance.reconciled else "recovered", accepted_rows, page.total,
            ))
        return CompanySyncStepResult(False, True, accepted_inputs=acceptance.accepted_inputs)

    def advance(self, scope: CompanySyncRoundScope, *, cancel_requested: Callable[[], bool], deadline: float) -> CompanySyncStepResult:
        if not self._initialized(scope):
            self.prepare_latest_coverage(scope)
            windows = self._partitions
            task = "initialize"
            if self._latest_only:
                task = "initialize_latest"
                today = scope.cutoff.date()
                windows = (tuple(DisclosurePartition(w.market, today, today) for w in self._latest_windows)
                           + tuple(DisclosurePartition(w.market, w.start, today - timedelta(days=1))
                                   for w in self._latest_windows if w.start < today))
            for initial_partition in windows:
                self._material.register_partition(
                    initial_partition,
                    scope.cutoff,
                    retain_started_edge=not self._latest_only,
                    daily=self._latest_only,
                )
            self._inputs.complete_task(scope.identity, "announcements", task, 0, CanonicalDigest(windows))
            return CompanySyncStepResult(False, True)
        work = self._work(scope)
        if isinstance(work, CompanyFinancialDirectoryLookup):
            operation = CompanyDownloadOperation(self._plan.family, "financial_directory", work.request)
            self._emit_download(operation)
            try:
                rows = self._source.financial_reports(work.request, observed_at=scope.cutoff)
            except (CompanyInputValidationFailure, CompanySourceFailure, DownloadValidationFailure) as exc:
                code = CompanyFailureCode(exc)
                if code != "access_denied" and IsTransientCompanyDocumentFailure(code):
                    raise
                self._inputs.complete_task(scope.identity, "financial_directory_failure", work.identity, 0, CanonicalDigest(code))
                self._emit_download(CompanyDownloadIssue(operation, code, material_accepted=False, action="defer"))
                return CompanySyncStepResult(False, True, source_calls=1, failure=code, gaps=("financial_original_directory_unverified",))
            if rows:
                self._material.register_disclosures(rows)
                if self._financial_documents is not None:
                    self._financial_documents.observe_directory(rows)
            self._inputs.complete_task(work.query_scope(scope.cutoff), "financial_directory", work.identity, len(rows), CanonicalDigest(rows))
            partition = self._partition(scope)
            if partition is not None:
                self._inputs.complete_announcement_turn(scope.identity, CanonicalDigest(partition), chose_unlock=True)
            return CompanySyncStepResult(False, True, accepted_inputs=len(rows), source_calls=1)
        if isinstance(work, _NewDocument):
            result = self._accept_document(scope, work)
            if work.before_partition is not None:
                self._inputs.complete_announcement_turn(scope.identity, CanonicalDigest(work.before_partition),
                    chose_unlock=_supplemental_ratio_kind(work.disclosure.title) is not None)
            return result
        if isinstance(work, DisclosurePartition):
            partition = work
            if not any(EvidenceMarket(code) == partition.market for code in self._current_codes):
                self._inputs.complete_task(scope.identity, "announcements", "ineligible_partition:" + CanonicalDigest(partition), 0, CanonicalDigest(("ineligible", partition)))
                return CompanySyncStepResult(False, True, gaps=("population_members_became_ineligible",))
            operation = CompanyDownloadOperation(self._plan.family, "announcement_page", partition)
            self._emit_download(operation)
            checking_union = partition.query is None and self._material.disclosure_queries(partition) == ()
            try:
                page = self._source.fetch(partition, order="desc")
            except UnconfirmedDirectoryRequestError:
                if self._latest_only:
                    raise
                # The journal refused this cursor before dispatch. Leave its
                # coverage open and drain independent annual work this run.
                self._blocked_directories.add(partition)
                code = "previous_directory_attempt_unconfirmed"
                return CompanySyncStepResult(False, True, failure=code, gaps=(code,))
            except CompanyInputValidationFailure as exc:
                if checking_union or str(exc) not in DISCLOSURE_PAGE_DRIFT:
                    raise
                self._material.restart_partition(partition)
                return self._directory_drift(partition, scope, operation, str(exc), None)
            except CompanySourceFailure as exc:
                code = CompanyFailureCode(exc)
                if (self._wall_clock is not None and self._configuration is not None
                    and code != "access_denied" and IsTransientCompanyDocumentFailure(code)):
                    delay = self._configuration.document_transient_retry_seconds
                    # The retry row survives restarts until this exact cursor advances.
                    if code in COMPANY_DIRECTORY_TIMEOUTS and self._material.partition_retry(partition) is None:
                        delay = min(delay, COMPANY_MAX_IDLE_RETRY_SECONDS)
                    retry_at = self._wall_clock() + timedelta(seconds=delay)
                    self._material.defer_partition(partition, code, retry_at)
                    self._emit_download(CompanyDownloadIssue(operation, code, material_accepted=False, action="defer", retry_at=retry_at))
                    return CompanySyncStepResult(False, True, failure=code, gaps=("announcement_directory_retry",))
                raise
            if checking_union:
                try:
                    acceptance = self._material.commit_query_coverage(partition, page, scope.cutoff)
                except DisclosureCoverageMismatchError as exc:
                    if exc.refresh_required or exc.missing_rows <= 0 or page.total <= 100 * partition.page_size:
                        raise
                    members = self._material.disclosure_members(partition)
                    if not members:
                        raise
                    queries = self._source.repair_queries(partition, members, missing_rows=exc.missing_rows)
                    if not queries or not self._material.split_query(partition, queries):
                        raise
                    self._emit_download(CompanyDownloadIssue(operation, str(exc), material_accepted=False, action="split"))
                    self._emit_download(CompanyDisclosureDownloadProgress(partition, "split", None, page.total))
                    return CompanySyncStepResult(False, True, source_calls=1)
                if self._financial_documents is not None:
                    self._financial_documents.observe_directory(page.rows, window_changed=acceptance.complete)
                if acceptance.reconciled:
                    self._emit_download(CompanyDisclosureDownloadProgress(partition, "reconciled", page.total, page.total))
                else:
                    if not acceptance.complete:
                        self._emit_download(CompanyDownloadIssue(operation, "cninfo_query_coverage_mismatch", material_accepted=True, action="retry"))
                    self._emit_download(CompanyDisclosureDownloadProgress(partition, "accepted", acceptance.accepted_inputs, page.total))
                return CompanySyncStepResult(False, True, accepted_inputs=acceptance.accepted_inputs, source_calls=1)
            if self._financial_documents is not None:
                self._financial_documents.observe_directory(page.rows, window_changed=not page.has_more)
            if page.total > 100 * partition.page_size:
                self._refine_partition(partition, scope)
                self._emit_download(CompanyDownloadIssue(
                    operation, "cninfo_partition_split_page_limit", material_accepted=False, action="split",
                ))
                self._emit_download(CompanyDisclosureDownloadProgress(partition, "split", None, page.total))
                return CompanySyncStepResult(False, True, source_calls=1)
            try:
                self._material.commit_page(partition, page, scope.cutoff)
            except CompanyInputValidationFailure as exc:
                if str(exc) not in DISCLOSURE_PAGE_DRIFT:
                    raise
                return self._directory_drift(partition, scope, operation, str(exc), page.total)
            self._emit_download(CompanyDisclosureDownloadProgress(
                partition, "accepted", partition.received_rows + len(page.rows), page.total,
            ))
            return CompanySyncStepResult(False, True, len(page.rows), 1)
        document = work
        if document is None:
            if self._next_retry is not None and self._wall_clock is not None:
                now = self._wall_clock()
                delay = max(0.0, (self._next_retry - now).total_seconds())
                gaps: tuple[str, ...] = ("announcement_retry_pending",)
                if self._downloads_resume_at is not None and self._downloads_resume_at > now:
                    gaps = (*gaps, "cninfo_document_cooldown")
                return CompanySyncStepResult(False, True, gaps=gaps, deferred=True,
                    retry_after_seconds=delay)
            gaps = self._original_gaps()
            if self._blocked_directories:
                code = "previous_directory_attempt_unconfirmed"
                return CompanySyncStepResult(False, False, failure=code, gaps=(code, *gaps))
            if self._latest_only:
                # The annual cursor can still have work once today's inputs are exhausted.
                return CompanySyncStepResult(
                    False, True, deferred=True, gaps=gaps or ("announcement_required_material_not_fully_verified",)
                )
            return CompanySyncStepResult(True, False, pending_count=None,
                gaps=("announcement_required_material_not_fully_verified", *gaps))
        if document.disclosure.codes[0] not in self._current_codes:
            self._inputs.complete_task(scope.identity, "announcements", "ineligible_document:" + _required_identity(document), 0, _required_identity(document))
            return CompanySyncStepResult(False, True, gaps=("population_members_became_ineligible",))
        return self._accept_document(scope, document)

    def _recover_document(
        self, scope: CompanySyncRoundScope, document: _RequiredDocument, extraction: CompanyDocumentExtraction,
    ) -> str | None:
        item = document.disclosure
        if extraction.payload_hash != document.payload_hash or hashlib.sha256(extraction.text.encode()).digest() != document.body_hash:
            self._inputs.complete_task(scope.identity, "announcements", "document:" + _required_identity(document), 0, CanonicalDigest(extraction.payload_hash.hex()))
            return "required_original_hash_mismatch"
        if not self._material.accept_required_document(scope, item, document.body_hash, document.payload_hash, text=extraction.text):
            return "required_original_not_accepted"
        self._inputs.complete_task(scope.identity, "announcements", "document:" + _required_identity(document), 1,
            CanonicalDigest((_required_identity(document), extraction.payload_hash.hex())))
        return None

    def _new_document(
        self, scope: CompanySyncRoundScope, *, priority_only: bool, prefer_unlock: bool, handoff: bool = False,
    ) -> Disclosure | None:
        if self._configuration is None or self._policies is None or self._wall_clock is None:
            return None
        if self._wall_clock().utcoffset() is None:
            raise ValueError("company_document_retry_clock_invalid")
        current_codes = frozenset(scope.codes).intersection(self._current_codes)
        if not current_codes:
            return None
        alternate: Disclosure | None = None
        other: Disclosure | None = None
        unused_reports: frozenset[int] | None = None
        protected: frozenset[str] | None = None
        today = scope.cutoff.date()
        scope_id = scope.identity
        unlock_window = (today.isoformat(), (today + timedelta(days=180)).isoformat())
        date_only_cutoff = scope.cutoff.replace(hour=0, minute=0, second=0, microsecond=0).isoformat()
        with self._session(self._material.path) as connection, SQLiteTransaction(connection):
            starts = {w.market: w.start.isoformat() for w in self._latest_windows}
            revision = """EXISTS(SELECT 1 FROM company_material_dependencies m WHERE m.disclosure_id=d.id
                AND m.code=c.code AND m.record_hash<>d.record_hash)"""
            projection = revision if self._latest_only else "0"
            selection = ("AND (d.published_at>=? OR revised OR retry.failure IS NOT NULL OR d.title LIKE '%限%售%' OR d.title LIKE '%质%押%')"
                         if self._latest_only else "")
            bounds = (min(starts.values()),) if self._latest_only else ()
            # Visit required bodies first, avoiding a date scan of every announcement.
            rows = connection.run(f"""SELECT d.*,c.code,retry.failure AS retry_failure,retry.retry_at,retry.ocr_policy_id,{projection} AS revised
                FROM company_document_requirements required
                CROSS JOIN disclosures d ON d.id=required.disclosure_id
                CROSS JOIN disclosure_codes c ON c.disclosure_id=d.id
                LEFT JOIN document_retries retry ON retry.disclosure_id=d.id AND retry.record_hash=d.record_hash AND retry.retry_policy_id=?
                WHERE d.source='cninfo' AND d.kind='announcement' AND d.body_checked=0
                AND d.published_at>=? AND d.published_at<=?
                {selection}
                AND (SELECT COUNT(*) FROM disclosure_codes members WHERE members.disclosure_id=d.id)=1
                ORDER BY d.published_at DESC,d.source_key""",
                (self._policies.standard, (scope.cutoff.date() - timedelta(days=365)).isoformat(), scope.cutoff.isoformat(), *bounds))
            for row in rows:
                if row["code"] not in current_codes:
                    continue
                title = row["title"]
                is_risk = _risk_priority(title)
                ratio_kind = _supplemental_ratio_kind(title)
                older = self._latest_only and row["published_at"] < starts[EvidenceMarket(row["code"])] and not row["revised"]
                if older and ratio_kind is None and not row["retry_failure"]:
                    continue
                if not is_risk and ratio_kind is None and (priority_only or other is not None):
                    continue
                if IsCompanyPledgeRevision(title) and not CompanyDocumentNeedsReview(title):
                    continue
                if ratio_kind == "pledge":
                    snapshot = connection.run("""SELECT p.day FROM company_ratio_observation r
                        JOIN company_pledge_day p ON r.scope=p.scope AND p.day=r.day
                        WHERE r.scope=? AND r.component='pledge' AND r.code=?""", (scope_id, row["code"])).fetchone()
                    if snapshot is None or not IsCompanyPledgePublicationVisible(
                        datetime.fromisoformat(row["published_at"]), date.fromisoformat(snapshot[0]), scope.cutoff
                    ):
                        continue
                if ratio_kind is not None and row["published_at"] == date_only_cutoff:
                    continue
                if ratio_kind == "listing":
                    days = connection.run("""SELECT day FROM company_ratio_observation
                        WHERE scope=? AND component='unlock' AND code=? AND day BETWEEN ? AND ? AND ratio>0""",
                        (scope_id, row["code"], *unlock_window)).fetchall()
                    if not days:
                        continue
                    if (older and not _may_match_unlock_day(title, tuple(date.fromisoformat(day[0]) for day in days))
                        and self._source.document_payload_hash(DecodeCompanyDisclosure(row)) is None):
                        continue
                if IsCompanyUnlockListingRevision(title) and not CompanyDocumentNeedsReview(title):
                    continue
                if CompanyFinancialOnlyReportPeriod(title) is not None:
                    if unused_reports is None:
                        with self._session(self._material.facts_path) as formal, SQLiteTransaction(formal):
                            unused_reports = ReadUnusedCompanyFinancialInputs(
                                connection, formal, tuple(sorted(current_codes)), scope.cutoff, self._extraction_hash,
                                cancel_requested=self._io_budget.stopped if self._io_budget is not None else None,
                            )
                    if row["id"] in unused_reports:
                        self._emit_download(CompanyUnusedReportProgress(row["source"], row["source_key"], row["record_hash"]))
                        continue
                if (self._defer_research and not is_risk and ratio_kind is None and not row["revised"]
                    and not row["retry_failure"] and IsCompanyResearchNotice(title)):
                    if protected is None:
                        protected = self._protected_research_codes(connection)
                    if row["code"] not in protected:
                        self._research_deferred = True
                        continue
                item = DecodeCompanyDisclosure(row)
                failure = row["retry_failure"]
                if failure and failure != COMPANY_DOCUMENT_OCR_REQUIRED:
                    # These retries belong to the disclosure revision, not the old round.
                    # Recheck new directory pages first, then apply the saved cooldown.
                    if self._latest_only and (handoff or priority_only) and _can_skip_body(failure):
                        continue
                    retry = DocumentRetry(failure, datetime.fromisoformat(row["retry_at"]), row["ocr_policy_id"])
                    if self._body_pending(scope, item, retry):
                        continue
                if self._download_deferred(item):
                    continue
                if ratio_kind is not None or is_risk:
                    if (ratio_kind is not None) == prefer_unlock:
                        return item
                    if alternate is None:
                        alternate = item
                elif other is None:
                    other = item
        return alternate or other

    def _protected_research_codes(self, collected: SQLiteConnection) -> frozenset[str]:
        """Keep prior cases, material dependencies and unfinished transfers on the current path."""
        codes = {row[0] for row in collected.run("""
            SELECT code FROM company_material_dependencies
            UNION SELECT code FROM company_field_repairs WHERE state<>'complete'
            UNION SELECT c.code FROM disclosure_codes c JOIN disclosures d ON d.id=c.disclosure_id
                JOIN document_tasks t ON t.source=d.source AND t.source_key=d.source_key
                WHERE d.body_checked=0
            UNION SELECT c.code FROM disclosure_codes c JOIN document_announcement_numbers n USING(disclosure_id)
            UNION SELECT c.code FROM disclosure_codes c JOIN disclosures d ON d.id=c.disclosure_id
                JOIN document_link_candidates l ON l.source=d.source AND l.source_key=d.source_key
            UNION SELECT c.code FROM disclosure_codes c JOIN disclosures d ON d.id=c.disclosure_id
                JOIN document_contract_link_rules l ON l.source=d.source AND l.source_key=d.source_key
            UNION SELECT code FROM document_supersessions
        """)}
        with self._session(self._material.facts_path) as formal, SQLiteTransaction(formal):
            codes.update(row[0] for row in formal.run("""
                SELECT code FROM company_risk_event UNION SELECT code FROM company_positive_event
                UNION SELECT code FROM company_review WHERE evidence_id IS NOT NULL
                UNION SELECT code FROM company_document_link
            """))
        return frozenset(codes)

    def _accept_document(
        self, scope: CompanySyncRoundScope, work: _NewDocument | _RequiredDocument,
    ) -> CompanySyncStepResult:
        assert self._configuration is not None and self._policies is not None and self._wall_clock is not None
        item = work.disclosure
        called = not self._source.document_ready(item)
        target = CompanyDocumentDownloadTarget(item.codes[0], item.source, item.identity)
        operation = CompanyDownloadOperation(self._plan.family, "document_extract", target, route="standard")
        try:
            if called:
                operation = replace(operation, kind="document_download", route=None)
                self._emit_download(operation)
                self._download_document(item, target, recovered=isinstance(work, _RequiredDocument))
                operation = replace(operation, kind="document_extract", route="standard")
            route: DocumentRoute = "standard"
            while True:
                self._emit_download(operation)
                try:
                    extraction = self._source.extract_document(item, route=route)
                    break
                except CompanyDocumentFailure as failure:
                    next_route = CompanyDocumentRouteForFailure(failure.reason)
                    if next_route == "standard" or next_route == route or route == "ocr":
                        raise
                    self._emit_download(CompanyDownloadIssue(operation, failure.reason, material_accepted=False, action="retry"))
                    route = next_route
                    operation = replace(operation, route=route)
            if isinstance(work, _RequiredDocument):
                rejection = self._recover_document(scope, work, extraction)
                if rejection is not None:
                    self._emit_download(CompanyDownloadIssue(operation, rejection, material_accepted=False, action="stop"))
                    return CompanySyncStepResult(False, False, gaps=(rejection,), failure=rejection)
            elif not self._material.commit_document(item, extraction, self._wall_clock(), cutoff=scope.cutoff):
                raise ValueError("company_announcement_material_changed")
        except (CompanyDocumentFailure, CompanySourceFailure) as failure:
            if isinstance(work, _RequiredDocument):
                return self._document_failure(item, operation, failure, called, "required_original_recovery_failed")
            code = CompanyFailureCode(failure)
            skip = self._latest_only and _can_skip_body(code)
            if skip or code == "access_denied" or not IsTransientCompanyDocumentFailure(code):
                key = CanonicalDigest((item, self._policies))
                if not self._inputs.task_done(scope.identity, "new_announcement_document", key):
                    self._inputs.complete_task(scope.identity, "new_announcement_document", key, 0, CanonicalDigest(code))
            gap = "latest_announcement_original_unverified" if skip else "announcement_document_failed"
            return self._document_failure(item, operation, failure, called, gap)
        except CompanyRawCapacityError as exc:
            self._emit_download(CompanyDownloadIssue(
                operation, "company_raw_capacity_unavailable", material_accepted=False, action="stop", capacity=exc.snapshot,
            ))
            return CompanySyncStepResult(False, False, gaps=("company_raw_capacity_unavailable",), pending_count=None)
        self._emit_download(CompanyDocumentDownloadProgress(
            code=target.code, source=target.source, reused=not called, recovered=isinstance(work, _RequiredDocument), official_id=target.official_id,
        ))
        if self._financial_documents is not None:
            self._financial_documents.observe_directory((item,))
        return CompanySyncStepResult(False, True, accepted_inputs=1, source_calls=int(called))

    def _document_failure(
        self, item: Disclosure, operation: CompanyDownloadOperation, exc: CompanyDocumentFailure | CompanySourceFailure,
        called: bool, gap: str,
    ) -> CompanySyncStepResult:
        assert self._configuration is not None and self._policies is not None and self._wall_clock is not None
        code = CompanyFailureCode(exc)
        if code == "disclosure_document_ocr_timeout" and self._material.document_ocr_timeouts(item, self._policies.ocr_retry):
            code = "disclosure_document_ocr_timeout_exhausted"
        transient = IsTransientCompanyDocumentFailure(code) and code != "access_denied"
        delay = self._configuration.document_transient_retry_seconds if transient else self._configuration.document_failure_retry_seconds
        attempted_at = self._wall_clock()
        if attempted_at.utcoffset() is None:
            raise ValueError("company_document_retry_clock_invalid") from exc
        retry_at = attempted_at + timedelta(seconds=delay)
        self._material.document_failure(item, self._policies.standard, code, attempted_at, retry_at,
            payload_hash=exc.payload_hash if isinstance(exc, CompanyDocumentFailure) else None,
            diagnostic=exc.diagnostic if isinstance(exc, CompanyDocumentFailure) else None, ocr_policy=self._policies.ocr_retry)
        if operation.kind == "document_download" and item.url.startswith(CNINFO_DOCUMENT_PREFIX):
            self._document_rejections = self._document_rejections + 1 if code == "http_555" else 0
            if self._document_rejections >= CNINFO_DOCUMENT_REJECTION_LIMIT:
                self._downloads_resume_at = retry_at
        if gap == "latest_announcement_original_unverified":
            self._emit_download(CompanyDownloadIssue(
                operation,
                code,
                material_accepted=False,
                action="skip",
                retry_at=retry_at if transient else None,
            ))
        elif code == "disclosure_document_ocr_timeout_exhausted":
            self._emit_download(CompanyDownloadIssue(operation, code, material_accepted=False, action="stop"))
        else:
            self._emit_download(CompanyDownloadIssue(operation, code, material_accepted=False, action="defer", retry_at=retry_at))
        return CompanySyncStepResult(False, True, source_calls=int(called), gaps=(gap,), failure=code)

    def _download_document(
        self, item: Disclosure, target: CompanyDocumentDownloadTarget, *, recovered: bool,
    ) -> None:
        self._source.download_document(item, attempt_limit=1)
        self._document_rejections = 0
        self._emit_download(CompanyDocumentDownloadProgress(
            code=target.code,
            source=target.source,
            reused=False,
            recovered=recovered,
            official_id=target.official_id,
            state="downloaded",
        ))


__all__ = ["CompanyRatioProducer", "CompanyAnnouncementProducer"]


def _download_failure(code: str) -> bool:
    return code.startswith("http_") or code in {
        "timeout", "access_denied", "rate_limited", "disclosure_document_encoding_unsupported",
        "disclosure_document_response_invalid", "disclosure_document_unavailable", "disclosure_document_oversized",
    }


def _can_skip_body(code: str) -> bool:
    """Only observed supplier failures or exhausted document extraction can be skipped."""
    if code == COMPANY_DOCUMENT_OCR_REQUIRED:
        return False
    return (CompanyDocumentRouteForFailure(code) != "standard" or _download_failure(code) or code in {
        "disclosure_document_encrypted", "disclosure_document_parse_timeout",
    })


def _supplemental_ratio_kind(title: str) -> Literal["listing", "schedule", "pledge"] | None:
    if CompanyDocumentNeedsReview(title):
        return None
    if IsCompanyUnlockListingNotice(title):
        return "listing"
    if IsCompanyUnlockScheduleNotice(title):
        return "schedule"
    if IsCompanyPledgeSummaryNotice(title):
        return "pledge"
    return None


def _may_match_unlock_day(title: str, days: tuple[date, ...]) -> bool:
    """Many issuer titles leave the listing date in the body only."""
    dates = re.findall(r"(20[0-9]{2})[-年]([0-9]{1,2})[-月]([0-9]{1,2})(?![0-9])", "".join(title.split()))
    mentioned = {(int(year), int(month), int(day)) for year, month, day in dates}
    return not mentioned or any((day.year, day.month, day.day) in mentioned for day in days)


def _risk_priority(title: str) -> bool:
    # A voluntary pledge not to reduce is still reviewable. Other risk cues in
    # the same title, and formal risk dependencies, keep their normal priority.
    return CompanyDocumentRiskRelevant(title.replace("自愿承诺不减持", ""))


def _required_identity(document: _RequiredDocument | None) -> str:
    return CanonicalDigest(None if document is None else (document.disclosure, document.body_hash.hex(), document.payload_hash.hex()))
