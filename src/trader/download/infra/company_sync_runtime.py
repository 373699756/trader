"""Company resource orchestration with explicit clients and one formal owner."""

import json
import logging
import sqlite3
from collections import defaultdict
from collections.abc import Callable, Iterator
from contextlib import AbstractContextManager, contextmanager, nullcontext
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from functools import partial
from pathlib import Path

from trader.download.application.company_financial_producer import (
    CompanyFinancialProducer,
    ResolveCompanyFinancialScoringQuery,
)
from trader.download.application.company_source_ports import (
    CompanyAnnualIncomeSourcePort,
    CompanyFinancialObservationSourcePort,
    CompanyOfficialDocumentSourcePort,
    CompanyRatioSourcePort,
)
from trader.download.application.company_sync import (
    CompanySyncProducerPort,
    InterruptedCompanySyncRound,
    ResumeCompanySyncPendingStep,
    RunCompanySyncRound,
)
from trader.download.domain.company_document_links import CompanyPublishedEvidenceLink
from trader.download.domain.company_event_extraction import CompanyDocumentNeedsReview
from trader.download.domain.company_events import CompanyDataState, CompanyEventPolicy, CompanyPositiveType
from trader.download.domain.company_evidence import (
    CompanyDatabaseIncompatibleError,
    CompanyDatabaseRole,
    CompanyDocumentPolicies,
    CompanyRatio,
    CompanySyncConfiguration,
    DisclosurePartition,
    EvidenceMarket,
    Market,
    StructuredCompanyQuery,
)
from trader.download.domain.company_facts import CompanyFacts
from trader.download.domain.company_field_results import CompanyFieldConclusion
from trader.download.domain.company_financial_admission import CompanyFinancialAdmission, CompanyFinancialRevisionProof
from trader.download.domain.company_normalization import ApplyCompanyFinancialAdmission, WithdrawCompanyFinancialValues
from trader.download.domain.company_pledge import IsCompanyPledgeSummaryNotice
from trader.download.domain.company_source_records import CompanyFinancialSourceObservation
from trader.download.domain.company_sync import (
    CompanyFinancialCursorIdentity,
    CompanyLatestSnapshot,
    CompanySourceCancelled,
    CompanySourceDownloadProgress,
    CompanySyncBudget,
    CompanySyncFamily,
    CompanySyncFamilyResult,
    CompanySyncInterrupted,
    CompanySyncPhasePlan,
    CompanySyncPhaseState,
    CompanySyncRoundIdentity,
    CompanySyncRoundRebuildBlocked,
    CompanySyncRoundResult,
    CompanySyncRoundScope,
    CompanySyncStepResult,
)
from trader.download.domain.company_unlock_notice import IsCompanyUnlockListingNotice, IsCompanyUnlockScheduleNotice
from trader.download.infra.company_announcement_preparation import (
    IsCompanyAnnouncementDirectoryComplete,
    ReadCompanyAnnouncementCoverage,
)
from trader.download.infra.company_document_link_rows import ReadCompanyDocumentLinks
from trader.download.infra.company_fact_rows import CompanyFactRowCache, ReadCompanyFactRows
from trader.download.infra.company_facts_index import (
    CompanyInputReceipt,
    CompanyPublicationIdentity,
    ReadCompanyPublicationIdentity,
    SQLiteCompanyFactsIndex,
)
from trader.download.infra.company_facts_protocol import (
    DATA_STATES,
    POSITIVE_TYPES,
    CompanyIdentifier,
    DecodeCompanyEnum,
)
from trader.download.infra.company_field_publication import CompanyFieldProofRulesHash, PublishedCompanyFieldResults
from trader.download.infra.company_field_recovery import RegisterCompanyMaterialDependencies
from trader.download.infra.company_field_result_rows import ReadCompanyFactsWithFieldResults
from trader.download.infra.company_financial_document_work import CompanyFinancialDocumentWork
from trader.download.infra.company_financial_input_use import (
    ReadUnusedCompanyFinancialInputs,
    ReadUnusedCompanyFinancialTargets,
)
from trader.download.infra.company_financial_observations import (
    HasVisibleCompanyFinancialScoringReceipt,
    ReadCompanyFinancialScoringSelection,
)
from trader.download.infra.company_financial_publication import (
    CompanyAdmittedFinancialMaterials,
    CompanyFinancialAdmissionMatches,
    CompanyFinancialAdmissionNeedsReceipts,
    CompanyFinancialAdmissionReceipts,
    CompanyFinancialConfirmationCodes,
    FindCompanyFinancialRevisionConflict,
    IsCompanyFinancialDirectoryEvidence,
    PrepareCompanyFinancialAdmissions,
)
from trader.download.infra.company_material_index import SQLiteCompanyMaterialIndex
from trader.download.infra.company_normalized_index import (
    CompanyNormalizationBaseline,
    CompanyPreparedRulesChanged,
    SQLiteCompanyNormalizedIndex,
)
from trader.download.infra.company_pipeline_queries import MarkCompanyDirty
from trader.download.infra.company_ratio_publication import (
    ApplyCompanyRatioProofs,
    CompanyRatioProof,
    CompanyRatioQueryDigest,
    PrepareCompanyRatioProofs,
    ReadCompanyRatioInputGaps,
)
from trader.download.infra.company_sync_annual_income import CompanyAnnualIncomeProducer
from trader.download.infra.company_sync_inputs import RecordRecoveredCompanyInput, SQLiteCompanySyncInputs
from trader.download.infra.company_sync_io import CompanySyncIoBudget
from trader.download.infra.company_sync_journal import SQLiteCompanySyncRoundJournal
from trader.download.infra.company_sync_preparation import PrepareCompanyIssuerInputs
from trader.download.infra.company_sync_producers import (
    CompanyAnnouncementProducer,
    CompanyRatioProducer,
)
from trader.infra.serialization.canonical_codec import CanonicalDigest
from trader.infra.sqlite_connection import SQLiteConnection, SQLiteConnectionOptions, SQLiteSession, SQLiteTransaction
from trader.infra.sqlite_policy import SQLiteIoPolicy
from trader.infra.sqlite_publication import SqlitePublicationError


def _settled_announcement_gaps(previous: tuple[str, ...], evidence: tuple[str, ...]) -> tuple[str, ...]:
    """Recount original documents at close, preserving unrelated journal findings."""
    retained = tuple(gap for gap in previous if gap not in {
        "latest_announcement_original_unverified", "financial_original_unverified",
    })
    return tuple(dict.fromkeys((*retained, *evidence)))


@dataclass(frozen=True, slots=True)
class _FieldDependencies:
    complete_financials: tuple[str, ...]
    complete_unlocks: frozenset[str]
    complete_pledges: frozenset[str]
    evidence: frozenset[str]


def _field_dependencies(formal: SQLiteConnection, codes: tuple[str, ...]) -> _FieldDependencies:
    """Read only the formal inputs that select raw materials for the watermark."""
    selected = (json.dumps(codes),)
    financials: list[str] = []
    unlocks: set[str] = set()
    pledges: set[str] = set()
    for row in formal.run("""SELECT code,finance_state,unlock_state,pledge_state FROM company_facts
            WHERE code IN (SELECT value FROM json_each(?)) ORDER BY code""", selected):
        code = CompanyIdentifier(row[0])
        if DecodeCompanyEnum(DATA_STATES, row[1]) is CompanyDataState.COMPLETE:
            financials.append(code)
        if DecodeCompanyEnum(DATA_STATES, row[2]) is CompanyDataState.COMPLETE:
            unlocks.add(code)
        if DecodeCompanyEnum(DATA_STATES, row[3]) is CompanyDataState.COMPLETE:
            pledges.add(code)
    evidence = frozenset(CompanyIdentifier(row[0]) for row in formal.run("""
        WITH selected AS (SELECT value AS code FROM json_each(?))
        SELECT r.source_key FROM company_risk_event e JOIN company_risk_evidence l ON l.risk_id=e.id
            JOIN company_evidence_ref r ON r.id=l.evidence_id WHERE e.code IN selected
        UNION ALL
        SELECT r.source_key FROM company_positive_event e JOIN company_positive_evidence l ON l.positive_id=e.id
            JOIN company_evidence_ref r ON r.id=l.evidence_id WHERE e.code IN selected
        UNION ALL
        SELECT r.source_key FROM company_review v JOIN company_evidence_ref r ON r.id=v.evidence_id
            WHERE v.code IN selected""", selected))
    return _FieldDependencies(tuple(financials), frozenset(unlocks), frozenset(pledges), evidence)


@dataclass(frozen=True)
class CompanySyncDatabases:
    normalized: SQLiteCompanyNormalizedIndex
    facts: SQLiteCompanyFactsIndex
    material: SQLiteCompanyMaterialIndex
    journal: SQLiteCompanySyncRoundJournal
    inputs: SQLiteCompanySyncInputs


@dataclass(frozen=True, slots=True)
class _RatioWatermark:
    batch: str | None
    issuers: frozenset[str]

    def changed_issuers(self, previous: "_RatioWatermark") -> frozenset[str]:
        if self.batch != previous.batch:
            # Include the former owners: an invalidated receipt can withdraw a proven value.
            return self.issuers | previous.issuers
        return self.issuers ^ previous.issuers


@dataclass(frozen=True, slots=True)
class CompanyFieldWatermark:
    """Inputs seen by one field pass, retained only until the next confirmed pass."""

    identity: str
    shared_identity: str
    publication: CompanyPublicationIdentity | None
    materials: frozenset[tuple[str, str, str, str, str | None, int, int]]
    coverage: frozenset[tuple[str, str, str, str]]
    complete_markets: frozenset[Market]
    revision_codes: frozenset[str]
    unlocks: frozenset[CompanyRatio]
    unlock_proofs: _RatioWatermark
    pledge_proofs: _RatioWatermark

    def changed_issuers(self, previous: "CompanyFieldWatermark", eligible: tuple[str, ...]) -> frozenset[str]:
        if previous.shared_identity != self.shared_identity:
            return frozenset(eligible)
        codes = {row[0] for row in self.materials ^ previous.materials}
        codes.update(item.code for item in self.unlocks ^ previous.unlocks)
        codes.update(self.unlock_proofs.changed_issuers(previous.unlock_proofs))
        codes.update(self.pledge_proofs.changed_issuers(previous.pledge_proofs))
        markets = {row[0] for row in self.coverage ^ previous.coverage}
        # Financial and ratio proofs depend on their own ranges within the annual window.
        if markets:
            codes.update(code for code in self.revision_codes | previous.revision_codes if EvidenceMarket(code) in markets)
        changed_markets = self.complete_markets ^ previous.complete_markets
        if changed_markets:
            codes.update(code for code in eligible if EvidenceMarket(code) in changed_markets)
        return frozenset(codes)


def _field_result(formal: SQLiteConnection, eligible_codes: tuple[str, ...], accepted: int,
    changed: tuple[str, ...], remaining: int,
) -> CompanySyncStepResult:
    pending = formal.run("""SELECT COUNT(*) FROM company_field_result
        WHERE applicable=1 AND state<>'verified' AND code IN (SELECT value FROM json_each(?))""",
        (json.dumps(eligible_codes),)).require_one()[0]
    return CompanySyncStepResult(not remaining, bool(remaining), accepted, changed_codes=changed, pending_count=pending + remaining,
        gaps=("field_proof_incomplete",) if pending else ())


@dataclass(frozen=True, kw_only=True)
class CompanySyncSources:
    financial: CompanyFinancialObservationSourcePort
    ratio: CompanyRatioSourcePort
    annual: CompanyAnnualIncomeSourcePort
    official: CompanyOfficialDocumentSourcePort
    read_document: Callable[[bytes], str]


@dataclass(frozen=True, kw_only=True)
class CompanySyncPolicies:
    event_policy: CompanyEventPolicy
    sqlite_policy: SQLiteIoPolicy
    document_configuration: CompanySyncConfiguration | None = None
    document_policies: CompanyDocumentPolicies | None = None
    financial_revision_proofs: tuple[CompanyFinancialRevisionProof, ...] = ()
    defer_research: bool = False


@dataclass(frozen=True, kw_only=True)
class CompanySyncObservers:
    scope: Callable[[CompanySyncRoundScope, StructuredCompanyQuery], None] | None = None
    family: Callable[[CompanySyncFamilyResult], None] | None = None
    download: Callable[[CompanySourceDownloadProgress], None] | None = None
    financial_scoring: Callable[[CompanySyncRoundScope], None] | None = None
    activity: Callable[[CompanySyncFamily], AbstractContextManager[None]] | None = None


class CompanySyncRuntime:
    """Injected resources only. Construction opens no files, HTTP or executors."""

    def __init__(
        self, databases: CompanySyncDatabases, *, sources: CompanySyncSources, policies: CompanySyncPolicies,
        observers: CompanySyncObservers = CompanySyncObservers(),
        io_budget: CompanySyncIoBudget | None = None,
        wall_clock: Callable[[], datetime] | None = None,
        source_ready: Callable[[], bool] | None = None,
        sleeper: Callable[[float], None] | None = None,
    ) -> None:
        normalized, facts, material = databases.normalized, databases.facts, databases.material
        journal, inputs = databases.journal, databases.inputs
        paths = (material.path, facts.path, journal.path)
        if any(path.is_symlink() for path in (*paths, normalized.path, inputs.path)) or any(
            left.resolve() == right.resolve() or left.exists() and right.exists() and left.samefile(right)
            for position, left in enumerate(paths) for right in paths[position + 1:]
        ) or normalized.path.resolve() != material.path.resolve() or inputs.path.resolve() != material.path.resolve():
            raise ValueError("company_sync_sources_must_share_one_separate_store")
        self.normalized, self.facts, self.material, self.journal, self.inputs = normalized, facts, material, journal, inputs
        self._event_policy, self._sqlite_policy = policies.event_policy, policies.sqlite_policy
        self._read_document = sources.read_document
        self._financial_source, self._ratio_source = sources.financial, sources.ratio
        self._annual_source, self._official_source = sources.annual, sources.official
        self._io_budget = io_budget
        self._document_configuration = policies.document_configuration
        self._document_policies = policies.document_policies
        self._wall_clock = wall_clock
        self._observe_scope = observers.scope
        self._observe = observers.family
        self._observe_download = observers.download
        self._observe_financial_scoring = observers.financial_scoring
        self._activity = observers.activity
        self._source_ready = source_ready
        self._sleeper = sleeper
        self._financial_revision_proofs = policies.financial_revision_proofs
        self._defer_research = policies.defer_research
        self._execution_scope: CompanySyncRoundScope | None = None
        self._execution_round_id = ""

    def initialize(self, codes: tuple[str, ...], cutoff: datetime, *, baseline: CompanyNormalizationBaseline | None = None) -> None:
        """Validate every existing store before creating any missing store.

        A clean source store cannot reuse a request cursor for discarded inputs.
        """
        scope = CompanySyncRoundScope(codes, cutoff)
        validations: tuple[tuple[CompanyDatabaseRole, Callable[[], None]], ...] = (
            (CompanyDatabaseRole.FACTS, self.facts.validate_existing),
            (CompanyDatabaseRole.SOURCES, self.material.validate_existing),
            (CompanyDatabaseRole.REQUEST_JOURNAL, self.journal.validate_existing),
        )
        for database_role, validate in validations:
            try:
                validate()
            except sqlite3.DatabaseError as exc:
                if str(exc) != "sqlite_schema_unsupported":
                    raise
                raise CompanyDatabaseIncompatibleError(database_role) from exc
        try:
            self.facts.verify_publication()
        except SqlitePublicationError:
            if baseline is not None:
                self.normalized.seed(baseline)
            elif not self.normalized.recover_publication_seal():
                raise
            self.facts.verify_publication()
        publication = self._read_publication_identity(self.facts.path)
        normalized_publication = self._read_publication_identity(self.material.path)
        if baseline is None:
            if publication is None and normalized_publication is None:
                self._release_scope_for_rebuild(scope)
            elif publication is not None and not self.material.path.exists():
                self.normalized.restore_missing_source(publication, lambda: self._release_scope_for_rebuild(scope, source_removed=True))
            elif publication is None or normalized_publication is None:
                raise ValueError("company_sync_explicit_typed_baseline_required")
        self.material.initialize()
        self.facts.initialize()
        self.journal.initialize()
        if baseline is not None:
            self.normalized.seed(baseline)
            return
        if publication is None and normalized_publication is None:
            initial = tuple(_unavailable(code, cutoff) for code in codes)
            identity = CompanyPublicationIdentity(bytes.fromhex(CanonicalDigest(("initial_unavailable_population", scope))), self.facts.extraction_hash, cutoff)
            self.normalized.seed(CompanyNormalizationBaseline(initial, (), (), (), identity, CompanyFieldProofRulesHash()))

    def _read_publication_identity(self, path: Path) -> CompanyPublicationIdentity | None:
        if not path.exists():
            return None
        check = self._io_budget.check if self._io_budget is not None else lambda: None
        with self._session(path, check=check, read_only=True) as connection:
            return ReadCompanyPublicationIdentity(connection)

    def _release_scope_for_rebuild(self, scope: CompanySyncRoundScope, *, source_removed: bool = False) -> None:
        if not self.journal.path.exists():
            return
        unfinished_round = self.journal.unfinished_round()
        if unfinished_round is None:
            return
        if scope.cutoff.date() <= unfinished_round.scope.cutoff.date():
            raise CompanySyncRoundRebuildBlocked("company_sync_rebuild_requires_later_scope")
        if self.journal.can_refresh(unfinished_round.round_id, source_removed=source_removed):
            self.journal.finish_refresh(unfinished_round.round_id, source_removed=source_removed)
        elif not self.journal.defer_unconfirmed_directory(unfinished_round.round_id, scope.cutoff):
            raise CompanySyncRoundRebuildBlocked("company_sync_rebuild_requires_previous_scope_reconciliation")

    def run(
        self, codes: tuple[str, ...], cutoff: datetime, budget: CompanySyncBudget, *,
        cancel_requested: Callable[[], bool], monotonic: Callable[[], float],
        financial_query: StructuredCompanyQuery | None = None, new_refresh: bool = True, latest_only: bool = False,
    ) -> CompanySyncRoundResult:
        self._execution_scope, self._execution_round_id = None, ""
        try:
            return self._run(codes, cutoff, budget, cancel_requested=cancel_requested, monotonic=monotonic,
                financial_query=financial_query, new_refresh=new_refresh, latest_only=latest_only)
        except (CompanySyncInterrupted, CompanySourceCancelled) as exc:
            if isinstance(exc, CompanySourceCancelled) and not cancel_requested() and monotonic() < budget.deadline:
                raise
            scope = self._execution_scope if self._execution_scope is not None else CompanySyncRoundScope(codes, cutoff)
            return InterruptedCompanySyncRound(
                self._execution_round_id, scope, budget, cancel_requested=cancel_requested, monotonic=monotonic,
            )

    def _run(
        self, codes: tuple[str, ...], cutoff: datetime, budget: CompanySyncBudget, *,
        cancel_requested: Callable[[], bool], monotonic: Callable[[], float],
        financial_query: StructuredCompanyQuery | None = None, new_refresh: bool = True, after_backfill: str | None = None,
        latest_only: bool = False, retry_handoff: bool = True, prior_pages: tuple[CompanySyncPhaseState, ...] = (),
    ) -> CompanySyncRoundResult:
        requested_scope = CompanySyncRoundScope(codes, cutoff)
        if cancel_requested() or monotonic() >= budget.deadline:
            return InterruptedCompanySyncRound(
                "", requested_scope, budget, cancel_requested=cancel_requested, monotonic=monotonic,
            )

        def check() -> None:
            if cancel_requested() or monotonic() >= budget.deadline:
                raise CompanySyncInterrupted("company_sync_step_interrupted")

        requested_source_limit = budget.max_source_calls
        unfinished_round = self.journal.unfinished_round() if after_backfill is None else None
        current_codes = frozenset(codes)
        exhausted = unfinished_round is not None and unfinished_round.max_source_calls is not None and unfinished_round.source_calls >= unfinished_round.max_source_calls
        resume_exhausted = unfinished_round is not None and exhausted and (
            budget.max_source_calls is None or cutoff.astimezone(unfinished_round.scope.cutoff.tzinfo).date() == unfinished_round.scope.cutoff.date())
        if unfinished_round is not None and new_refresh and (codes != unfinished_round.scope.codes or cutoff != unfinished_round.scope.cutoff) and self.journal.can_refresh(unfinished_round.round_id):
            if cutoff < unfinished_round.scope.cutoff:
                raise ValueError("company_sync_refresh_cutoff_before_active")
            if not resume_exhausted and self._handoff_recovered(unfinished_round.scope, requested_scope, check):
                # A terminal predecessor can contribute its closed batch before
                # its round is released for a new network scope.
                self._publish_financial_scoring(
                    unfinished_round.scope,
                    ResolveCompanyFinancialScoringQuery(unfinished_round.scope.cutoff, next(plan for plan in unfinished_round.plans if plan.family is CompanySyncFamily.FINANCIAL)),
                    tuple(code for code in unfinished_round.scope.codes if code in current_codes),
                )
                self.journal.finish_refresh(unfinished_round.round_id)
                unfinished_round = None
        elif (unfinished_round is not None and new_refresh and requested_scope.cutoff.date() > unfinished_round.scope.cutoff.date()
            and self.journal.defer_unconfirmed_directory(unfinished_round.round_id, requested_scope.cutoff)):
            logging.getLogger(__name__).warning("公司旧轮次公告响应未确认，保留已占用额度和原请求。新范围独立推进。")
            unfinished_round = None
        if unfinished_round is not None:
            scope = unfinished_round.scope
            self._execution_round_id = unfinished_round.round_id
            if budget.max_source_calls is not None and unfinished_round.max_source_calls is not None:
                budget = replace(budget, max_source_calls=unfinished_round.max_source_calls)
        else:
            scope = requested_scope
        self._execution_scope = scope
        eligible_codes = tuple(code for code in scope.codes if code in current_codes)
        population_gaps = tuple(reason for changed, reason in (
            (eligible_codes != scope.codes, "population_members_became_ineligible"),
            (any(code not in scope.codes for code in codes), "new_population_members_wait_for_refresh"),
        ) if changed)
        check()
        def annual_facts() -> tuple[CompanyFacts, ...]:
            with self._session(self.facts.path, check=check, read_only=True) as formal, SQLiteTransaction(formal):
                selected = tuple(row[0] for row in formal.run(
                    "SELECT DISTINCT code FROM company_positive_event WHERE event_type=? ORDER BY code",
                    (POSITIVE_TYPES[CompanyPositiveType.OPERATING_CONTRACT],)) if row[0] in eligible_codes)
                return ReadCompanyFactRows(formal, selected)
        plan = next(plan for plan in unfinished_round.plans if plan.family is CompanySyncFamily.FINANCIAL) if unfinished_round else None
        query = financial_query or ResolveCompanyFinancialScoringQuery(scope.cutoff, plan)
        def publish_financial_scoring(selected: CompanySyncRoundScope) -> None:
            check()
            self._publish_financial_scoring(selected, query, eligible_codes)

        fields = _FieldProducer(self, monotonic, eligible_codes, query)

        def financial_handoff_ready(round_id: str) -> bool:
            cursor = self.normalized.cursor(query, scope.codes, scope.cutoff)
            if cursor is None:
                return True
            # The journal checks the rejection and receipt. An open cursor must
            # still point at that exact request, never a different partial page.
            rejected = CompanySyncPhaseState(CompanyFinancialCursorIdentity(query, cursor), True)
            return self.journal.completed_state(round_id, CompanySyncFamily.FINANCIAL) == rejected

        def closed_reports() -> tuple[CompanyFinancialSourceObservation, ...] | None:
            if self.normalized.cursor(query, scope.codes, scope.cutoff) is not None:
                return None
            return self.normalized.latest_financial_observations(query, scope.codes, scope.cutoff)

        announcements = CompanyAnnouncementProducer(self.inputs, self.material, self._official_source, scope,
            sqlite_policy=self._sqlite_policy, extraction_hash=self.facts.extraction_hash, io_budget=self._io_budget,
            current_codes=eligible_codes, configuration=self._document_configuration, policies=self._document_policies,
            wall_clock=self._wall_clock, observe_download=self._observe_download, latest_only=latest_only,
            financial_documents=CompanyFinancialDocumentWork(closed_reports, eligible_codes, scope, self._financial_revision_proofs),
            defer_research=self._defer_research)
        if self._document_configuration is not None:
            announcements.restore_document_cooldown(self.journal.recent_document_rejections())
        annual = CompanyAnnualIncomeProducer(self.inputs, self._annual_source, annual_facts,
            current_codes=eligible_codes, observe_download=self._observe_download)
        ratios = (
            CompanyRatioProducer(self.inputs, self._ratio_source,
                StructuredCompanyQuery("pledge", scope.cutoff.date() - timedelta(days=365), scope.cutoff.date()),
                current_codes=eligible_codes, observe_download=self._observe_download),
            CompanyRatioProducer(self.inputs, self._ratio_source,
                StructuredCompanyQuery("unlock", scope.cutoff.date(), scope.cutoff.date() + timedelta(days=min(180, self._event_policy.unlock_days))),
                current_codes=eligible_codes, observe_download=self._observe_download),
        )
        producers: tuple[CompanySyncProducerPort, ...] = (
            CompanyFinancialProducer(self.normalized, self._financial_source, query, qualification_gaps=(
                "latest_financial_population_unverified", "financial_first_disclosure_revision_unverified"),
                current_codes=eligible_codes, observe_download=self._observe_download, publish_scoring=publish_financial_scoring),
            *ratios,
            announcements,
            annual,
            fields,
        )

        def handoff_pages(round_id: str) -> tuple[CompanySyncPhaseState, ...] | None:
            pages: tuple[CompanySyncPhaseState, ...] = ()
            if not self._ratio_inputs_closed(scope):
                if not latest_only or not eligible_codes or self.inputs.pledge_day(scope.identity) is None:
                    return None
                pages = tuple(state for ratio in ratios if (state := ratio.state(scope)).source_required)
                if not pages or any(page.ratio_cursor is None for page in pages):
                    return None
            if not self.journal.can_handoff_backfill(round_id, requested_scope.cutoff, latest_only=latest_only,
                                                     open_ratios=pages):
                return None
            return pages

        plans = tuple(producer.plan for producer in producers)
        if (unfinished_round is not None and CompanySyncRoundIdentity(scope, plans) == unfinished_round.round_id
            and self.journal.outstanding(unfinished_round.round_id, CompanySyncFamily.FIELDS) is not None):
            check()
            self.normalized.resume_prepared_fields(scope.cutoff)
        if (new_refresh and unfinished_round is not None and requested_scope.cutoff > scope.cutoff
            and CompanySyncRoundIdentity(scope, plans) == unfinished_round.round_id
            and (pages := handoff_pages(unfinished_round.round_id)) is not None
            and financial_handoff_ready(unfinished_round.round_id)
            and (latest_only or self.material.can_retain_backfill(
                tuple(sorted({EvidenceMarket(code) for code in scope.codes})), scope.cutoff.date(), requested_scope.cutoff.date()))
            and (not latest_only or not self.inputs.task_done(scope.identity, "announcements", "initialize_latest")
                 or announcements.latest_inputs_settled(scope, handoff=True))
            and self.inputs.pending_annual_request(scope.identity) is None and not annual.state(scope).source_required):
            # Source plans are frozen. The journal retains both local proof-rule
            # identities when the same scope needs a new proof before handoff.
            self.journal.begin(scope, plans, max_source_calls=budget.max_source_calls)
            finished = ResumeCompanySyncPendingStep(self.journal, (fields,), scope, unfinished_round.round_id, budget,
                monotonic=monotonic, cancel_requested=cancel_requested)
            if finished and budget.max_steps is not None:
                if budget.max_steps == 1:
                    return CompanySyncRoundResult(unfinished_round.round_id, scope, (), False, True, "", pause_reason="step_limit")
                budget = replace(budget, max_steps=budget.max_steps - 1)
            check()
            publish_financial_scoring(scope)
            scoring_may_be_deferred = self.normalized.has_pending_publication()
            state = fields.state(scope)
            previous = self.journal.family(unfinished_round.round_id, CompanySyncFamily.FIELDS)
            if self.journal.completed_state(unfinished_round.round_id, CompanySyncFamily.FIELDS) != state or previous is None or previous.result.can_continue:
                self.journal.start(unfinished_round.round_id, CompanySyncFamily.FIELDS, state)
                prepared = fields.advance(scope, cancel_requested=cancel_requested, deadline=budget.deadline)
                self.journal.finish(unfinished_round.round_id, CompanySyncFamily.FIELDS, prepared)
                if budget.max_steps is not None:
                    if budget.max_steps == 1:
                        return CompanySyncRoundResult(unfinished_round.round_id, scope, (), False, True, "", pause_reason="step_limit")
                    budget = replace(budget, max_steps=budget.max_steps - 1)
            last_field = self.journal.family(unfinished_round.round_id, CompanySyncFamily.FIELDS)
            if (last_field is not None and last_field.result.processed_scope_complete and not last_field.result.failure
                and not self.normalized.has_pending_publication() and self._annual_inputs_settled(scope, check)
                and not annual.state(scope).source_required and self._handoff_recovered(scope, requested_scope, check)):
                if scoring_may_be_deferred:
                    publish_financial_scoring(scope)
                check()
                return self._run(codes, cutoff, replace(budget, max_source_calls=requested_source_limit), cancel_requested=cancel_requested, monotonic=monotonic,
                    financial_query=financial_query, new_refresh=new_refresh, after_backfill=unfinished_round.round_id,
                    latest_only=latest_only, prior_pages=pages)
        round_id = (self.journal.begin(scope, plans, max_source_calls=budget.max_source_calls) if after_backfill is None else
            self.journal.begin(scope, plans, max_source_calls=budget.max_source_calls, after_backfill=after_backfill,
                               latest_only=latest_only, open_ratios=prior_pages))
        if after_backfill is not None:
            logging.getLogger(__name__).warning("公司资料交接：旧轮次 %s 保留已确认页、失败记录与请求账本。新轮次 %s 截止 %s，优先获取最新资料，并复核上次盘中所查日期。", after_backfill[:12], round_id[:12], scope.cutoff.isoformat())
        self._execution_round_id = round_id
        if self._observe_scope is not None:
            self._observe_scope(scope, query)
        self.material.set_population(eligible_codes)
        if latest_only:
            announcements.prepare_latest_coverage(scope)
        elif not self.inputs.task_done(scope.identity, "announcements", "initialize"):
            self.material.recheck_prior_intraday(
                tuple(sorted({EvidenceMarket(code) for code in scope.codes})), scope.cutoff
            )
        # Current local proof and exact material needs precede any optional
        # network. The same fields owner runs again after source acceptance.
        preflight_task = "preflight:" + fields.plan.request_hash
        if not self.inputs.task_done(scope.identity, "fields", preflight_task):
            recovered = ResumeCompanySyncPendingStep(self.journal, producers, scope, round_id, budget,
                monotonic=monotonic, cancel_requested=cancel_requested, observe=self._observe,
                activity=self._activity, recover_directory=announcements.recover_directory, recover_document=announcements.recover_document)
            if recovered:
                if budget.max_steps == 1:
                    return CompanySyncRoundResult(round_id, scope, (), False, True, "", pause_reason="step_limit")
                if budget.max_steps is not None:
                    budget = replace(budget, max_steps=budget.max_steps - 1)
            pending = self.journal.outstanding(round_id, CompanySyncFamily.FIELDS)
            if pending is None:
                self.journal.start(round_id, CompanySyncFamily.FIELDS, CompanySyncPhaseState(CanonicalDigest("field_preflight"), False))
            activity = self._activity(CompanySyncFamily.FIELDS) if self._activity is not None else nullcontext()
            with activity:
                try:
                    prepared = fields.advance(scope, cancel_requested=cancel_requested, deadline=budget.deadline)
                except CompanySyncInterrupted:
                    return InterruptedCompanySyncRound(
                        round_id, scope, budget, cancel_requested=cancel_requested, monotonic=monotonic,
                    )
                self.journal.finish(round_id, CompanySyncFamily.FIELDS, replace(prepared, processed_scope_complete=False, can_continue=True, deferred=True))
                if prepared.failure is None:
                    self.inputs.complete_task(
                        scope.identity, "fields", preflight_task, prepared.accepted_inputs or 0,
                        CanonicalDigest((prepared.changed_codes, fields.plan)),
                    )
            if self._observe is not None:
                confirmed = self.journal.family(round_id, CompanySyncFamily.FIELDS)
                if confirmed is not None:
                    self._observe(confirmed)
            if budget.max_steps == 1:
                current = self.journal.family(round_id, CompanySyncFamily.FIELDS)
                return CompanySyncRoundResult(round_id, scope, (current,) if current is not None else (), False, True, "",
                    pause_reason="step_limit")
            if budget.max_steps is not None:
                budget = replace(budget, max_steps=budget.max_steps - 1)
        try:
            def family_needed(family: CompanySyncFamily) -> bool:
                if family is CompanySyncFamily.FIELDS:
                    return not fields.rules_changed
                if latest_only and family is CompanySyncFamily.ANNOUNCEMENTS:
                    return not announcements.latest_inputs_complete(scope)
                # Annual income is an on-demand denominator for a current
                # operating contract. It does not enumerate past announcements.
                return True

            with self.material.keep_wal_open() if budget.deadline == float("inf") else nullcontext():
                result = RunCompanySyncRound(self.journal, producers, scope, budget, monotonic=monotonic,
                    cancel_requested=cancel_requested, observe=self._observe, activity=self._activity,
                    recover_directory=announcements.recover_directory, recover_document=announcements.recover_document, source_ready=self._source_ready,
                    verify_document=partial(announcements.verify_document, attempt_context=self.journal.verify_document_request),
                    sleeper=self._sleeper, transient_retry_seconds=(
                        self._document_configuration.document_transient_retry_seconds if self._document_configuration else None),
                    after_resume=publish_financial_scoring if self._wall_clock is not None else None,
                    family_needed=family_needed,
                    financial_material_pending=lambda: announcements.financial_material_pending(scope))
        except CompanySyncInterrupted:
            return InterruptedCompanySyncRound(
                round_id, scope, budget, cancel_requested=cancel_requested, monotonic=monotonic,
            )
        if population_gaps:
            result = replace(result, families=tuple(replace(item, result=replace(item.result,
                gaps=item.result.gaps + tuple(gap for gap in population_gaps if gap not in item.result.gaps))) for item in result.families))
        if result.paused:
            return result
        check()
        if (latest_only and retry_handoff and not fields.rules_changed
            and scope.cutoff < requested_scope.cutoff and announcements.latest_inputs_settled(scope, handoff=True)
            and handoff_pages(round_id) is not None):
            return self._run(codes, cutoff, budget, cancel_requested=cancel_requested, monotonic=monotonic,
                financial_query=financial_query, new_refresh=new_refresh, latest_only=True, retry_handoff=False)
        evidence = announcements.settled_evidence(scope)
        if evidence is not None:
            # The same journal also owns annual backfill. Never close its cursor
            # just because the current command has no more work.
            result = replace(result, families=tuple(
                replace(item, result=replace(
                    item.result, processed_scope_complete=True, can_continue=False, deferred=False, pending_count=0,
                    gaps=_settled_announcement_gaps(item.result.gaps, evidence),
                )) if item.family is CompanySyncFamily.ANNOUNCEMENTS and item.result.failure is None
                and item.result.retry_after_seconds is None else item
                for item in result.families
            ))
        check()
        # Fill reconciles the original fixed scope. A latest refresh must reach
        # the new requested cutoff even if it resumed the same journal first.
        latest, verified_inputs = self._input_snapshot(result, requested_scope if latest_only else scope, query, evidence)
        if latest_only and evidence is not None:
            latest = replace(latest, document_gaps=announcements.document_gaps())
        financial_gaps = tuple(reason for present, reason in (
            (latest.financial_skipped_rows, "financial_rows_skipped"),
            (latest_only and latest.financial_conflict_stocks, "latest_financial_revision_conflict"),
        ) if present)
        with self._session(self.material.path, read_only=True, check=check) as raw, SQLiteTransaction(raw):
            ratio_gaps = ReadCompanyRatioInputGaps(
                raw, scope, eligible_codes, unlock_days=self._event_policy.unlock_days, check=check,
            )
        evidence_gaps = {
            CompanySyncFamily.FINANCIAL: financial_gaps,
            CompanySyncFamily.PLEDGE: ratio_gaps.pledge,
            CompanySyncFamily.UNLOCK: ratio_gaps.unlock,
        }
        result = replace(result, families=tuple(
            replace(item, result=replace(item.result, gaps=(*item.result.gaps, *evidence_gaps[item.family])))
            if evidence_gaps.get(item.family) else item for item in result.families
        ))
        if latest.financial_conflict_stocks and not latest_only:
            verified_inputs = False
        settled = (verified_inputs and not fields.rules_changed and self.journal.outstanding_family(round_id) is None
            and not self.normalized.has_pending_publication() and not self.inputs.pending_recovered(scope.identity)
            and self.inputs.pending_annual_request(scope.identity) is None and not annual.state(scope).source_required
            and self._annual_inputs_settled(scope, check))
        check()
        return replace(result, latest=replace(latest, ready=latest.ready and settled) if latest_only else None,
                       inputs_settled=settled)

    def _input_snapshot(
        self,
        result: CompanySyncRoundResult,
        requested: CompanySyncRoundScope,
        query: StructuredCompanyQuery,
        evidence: tuple[str, ...] | None,
    ) -> tuple[CompanyLatestSnapshot, bool]:
        scope = result.scope
        batch = self.normalized.financial_batch(query, scope.codes, scope.cutoff)
        observations = self.normalized.latest_financial_observations(query, scope.codes, scope.cutoff)
        visible_at = self._wall_clock() if self._wall_clock else scope.cutoff
        check = self._io_budget.check if self._io_budget else lambda: None
        with self._session(self.facts.path, read_only=True, check=check) as formal, SQLiteTransaction(formal):
            published = ReadCompanyFinancialScoringSelection(formal, scope.codes, visible_at, self.facts.extraction_hash)
            latest_by_code = {item.observation.financial.code: item.observation for item in published.readable}
            matched = 0
            conflicts = []
            older = []
            for item in observations:
                actual = latest_by_code.get(item.financial.code)
                if actual is None:
                    if (item.financial.code, item.record_hash) in published.conflicting_records:
                        conflicts.append(item.financial.code)
                    continue
                if actual.record_hash == item.record_hash:
                    matched += 1
                elif actual.financial.report_date > item.financial.report_date:
                    older.append(item)
            if older:
                # A provider can return an older period after a newer one was
                # published. Verify both receipts without changing D25's choice.
                with self._session(self.material.path, read_only=True, check=check) as raw, SQLiteTransaction(raw):
                    retired = ReadUnusedCompanyFinancialTargets(
                        raw, formal, older, scope.cutoff, self.facts.extraction_hash,
                        cancel_requested=self._io_budget.stopped if self._io_budget else None,
                    )
                confirmed_reports = {fact.code: fact.latest_financial for fact in ReadCompanyFactRows(formal, tuple(sorted(retired)))}
                for item in older:
                    check()
                    code = item.financial.code
                    if (confirmed_reports.get(code) == latest_by_code[code].financial
                        and HasVisibleCompanyFinancialScoringReceipt(formal, item, visible_at, self.facts.extraction_hash)):
                        matched += 1
        latest_announcements = evidence is not None and "latest_announcement_original_unverified" not in evidence
        confirmed = (requested == scope and batch.pages_complete and matched + len(conflicts) == batch.latest_observed_stocks
            and self._ratio_inputs_closed(scope) and evidence is not None and bool(result.publication_hash)
            and all(family.result.failure is None and family.unknown_attempts == 0 for family in result.families)
            and any(family.family is CompanySyncFamily.FIELDS and family.result.processed_scope_complete
                    for family in result.families))
        return CompanyLatestSnapshot(requested.cutoff, batch.latest_observed_stocks, matched,
            sum(count for _, count in batch.missing_fields), self.inputs.ratio_download_progress(scope.identity, "pledge"),
            self.inputs.ratio_download_progress(scope.identity, "unlock"), latest_announcements,
            confirmed and latest_announcements and not conflicts and not batch.skipped_rows
            and evidence is not None and "financial_original_unverified" not in evidence,
            financial_conflict_codes=tuple(sorted(conflicts)), financial_skipped_rows=batch.skipped_rows), confirmed

    def _ratio_inputs_closed(self, scope: CompanySyncRoundScope) -> bool:
        identity = scope.identity
        if self.inputs.pledge_day(identity) is None:
            return False
        return all(p is not None and p.accepted_pages == p.expected_pages and p.accepted_rows == p.expected_rows for p in (
            self.inputs.ratio_download_progress(identity, "pledge"), self.inputs.ratio_download_progress(identity, "unlock")))

    def _handoff_recovered(
        self, previous: CompanySyncRoundScope, upcoming: CompanySyncRoundScope, check: Callable[[], None],
    ) -> bool:
        """Requeue only work that a later publication prevented the old round from processing."""
        pending = self.inputs.pending_recovered(previous.identity)
        if not pending:
            return True
        codes = {item.code for item in pending}.intersection(upcoming.codes)
        if not codes:
            return True
        with self._session(self.facts.path, check=check, read_only=True) as formal, SQLiteTransaction(formal):
            facts = ReadCompanyFactRows(formal, sorted(codes))
            if len(facts) != len(codes) or any(not previous.cutoff < fact.published_at <= upcoming.cutoff for fact in facts):
                return False
        # A retry before the journal handoff may see the same input again. Keep
        # the original receipt pending and let only the new scope acknowledge it.
        identity = upcoming.identity
        with self._session(self.material.path, check=check, read_only=False) as raw, SQLiteTransaction(raw, immediate=True):
            for item in pending:
                check()
                if item.code in codes:
                    RecordRecoveredCompanyInput(raw, identity, item)
        return True

    def _annual_inputs_settled(self, scope: CompanySyncRoundScope, check: Callable[[], None]) -> bool:
        incomes = self.inputs.annuals(scope.identity)
        if not incomes:
            return True
        with self._session(self.facts.path, check=check, read_only=True) as formal:
            return all(formal.run("""SELECT 1 FROM company_input_receipt WHERE source='eastmoney_annual_income'
                AND source_key=? AND code=? AND record_hash=? AND extraction_hash=? AND outcome='valid' LIMIT 1""",
                (row.source_key, row.code, row.record_hash, self.facts.extraction_hash)).fetchone() is not None for row in incomes)

    def _publish_financial_scoring(
        self,
        scope: CompanySyncRoundScope,
        query: StructuredCompanyQuery,
        eligible_codes: tuple[str, ...],
    ) -> None:
        if self._wall_clock is None:
            return
        published = self.normalized.publish_financial_scoring(
            query, scope.codes, scope.cutoff, eligible_codes=eligible_codes, available_at=self._wall_clock(),
        )
        if published and self._observe_financial_scoring is not None:
            self._observe_financial_scoring(scope)

    def clean_material(self, cutoff: datetime) -> None:
        """Explicit maintenance; publication never calls this operation."""
        self.material.clean_material(cutoff)

    def field_watermark(self, scope: CompanySyncRoundScope, eligible_codes: tuple[str, ...], check: Callable[[], None], *,
        financial_query: StructuredCompanyQuery | None = None,
    ) -> CompanyFieldWatermark:
        check()
        eligible = frozenset(eligible_codes)
        markets = tuple(sorted({EvidenceMarket(code) for code in eligible_codes}))
        material: list[tuple[str, str, str, str, str | None, int, int]] = []
        with self._session(self.facts.path, check=check, read_only=True) as formal, SQLiteTransaction(formal):
            dependencies = _field_dependencies(formal, eligible_codes)
            publication = ReadCompanyPublicationIdentity(formal)
            signed_material = CompanyAdmittedFinancialMaterials(formal)
        unlock_open = eligible.difference(dependencies.complete_unlocks)
        retained_unlock_codes: set[str] = set()
        unlock_codes = set(dependencies.complete_unlocks)
        pledge_codes = set(dependencies.complete_pledges)
        financial_proofs = self._financial_revision_proofs
        identities = tuple(sorted(dependencies.evidence
            | {proof.original.identity for proof in financial_proofs if proof.original.codes[0] in eligible}
            | {key for code, key in signed_material if code in eligible}))
        with self._session(self.material.path, check=check, read_only=True) as raw, SQLiteTransaction(raw):
            unused_reports: frozenset[int] = frozenset()
            complete = dependencies.complete_financials
            if complete:
                with self._session(self.facts.path, check=check, read_only=True) as formal, SQLiteTransaction(formal):
                    if ReadCompanyPublicationIdentity(formal) == publication:
                        unused_reports = ReadUnusedCompanyFinancialInputs(raw, formal, complete, scope.cutoff,
                            self.facts.extraction_hash, cancel_requested=self._io_budget.stopped if self._io_budget else None)
            confirmation_codes = CompanyFinancialConfirmationCodes(raw, scope.cutoff) & eligible
            coverage = tuple((row[0], row[1], row[2], row[3]) for row in raw.run(
                "SELECT market,start_date,end_date,checked_at FROM coverage "
                f"WHERE market IN ({','.join('?' for _ in markets)}) ORDER BY market,start_date,end_date",
                markets,
            )) if markets else ()
            complete_markets = frozenset(market for market in markets if IsCompanyAnnouncementDirectoryComplete(
                raw, DisclosurePartition(market, scope.cutoff.date() - timedelta(days=365), scope.cutoff.date()), scope.cutoff))
            confirmed = tuple(sorted(confirmation_codes | {code for code, _ in signed_material if code in eligible}))
            for offset in range(0, len(confirmed), 128):
                check()
                batch = confirmed[offset:offset + 128]
                rows = raw.run("""SELECT c.code,d.source,d.source_key,d.record_hash,d.body_hash,d.body_checked,d.body_retained,d.title,d.id
                    FROM disclosure_codes c CROSS JOIN disclosures d ON d.id=c.disclosure_id
                    WHERE d.kind='announcement' AND d.published_at BETWEEN ? AND ?
                    AND c.code IN (""" + ",".join("?" for _ in batch) + ")",
                    ((scope.cutoff.date() - timedelta(days=365)).isoformat(), scope.cutoff.isoformat(), *batch))
                for row in rows:
                    if row[8] not in unused_reports and IsCompanyFinancialDirectoryEvidence(row[7]):
                        material.append((row[0], row[1], row[2], row[3], row[4].hex() if row[4] else None, row[5], row[6]))
            if eligible_codes:
                check()
                # Start with documents that actually require a body. Unary + keeps
                # SQLite from probing every (disclosure_id, code) combination.
                required_rows = raw.run("""SELECT c.code,d.source,d.source_key,d.record_hash,d.body_hash,d.body_checked,d.body_retained,d.title,
                    CASE WHEN d.source='cninfo' AND d.body_checked=1 AND d.body_retained=1 THEN
                      EXISTS(SELECT 1 FROM document_extractions x WHERE x.disclosure_id=d.id AND x.record_hash=d.record_hash)
                      AND NOT EXISTS(SELECT 1 FROM disclosure_codes m WHERE m.disclosure_id=d.id AND m.code<>c.code)
                    ELSE 0 END,d.id
                    FROM company_document_requirements required
                    CROSS JOIN disclosures d ON d.id=required.disclosure_id
                    CROSS JOIN disclosure_codes c ON c.disclosure_id=d.id
                    WHERE d.kind='announcement' AND d.published_at>=? AND d.published_at<=?
                    AND +c.code IN (SELECT value FROM json_each(?))""",
                    ((scope.cutoff.date() - timedelta(days=365)).isoformat(), scope.cutoff.isoformat(), json.dumps(eligible_codes)))
                for index, row in enumerate(required_rows, 1):
                    if index % 512 == 0:
                        check()
                    if row[9] in unused_reports:
                        continue
                    material.append((row[0], row[1], row[2], row[3], row[4].hex() if isinstance(row[4], bytes) else None, row[5], row[6]))
                    if row[8] and row[0] in unlock_open and IsCompanyUnlockListingNotice(row[7]) and not CompanyDocumentNeedsReview(row[7]):
                        retained_unlock_codes.add(row[0])
                    if row[8] and (IsCompanyUnlockListingNotice(row[7]) or IsCompanyUnlockScheduleNotice(row[7])):
                        unlock_codes.add(row[0])
                    if row[8] and IsCompanyPledgeSummaryNotice(row[7]):
                        pledge_codes.add(row[0])
            # Only complete query receipts can promote a single release or a confirmed empty schedule.
            # Their issuer decisions also depend on intervening disclosures outside the body queue.
            unlock_batch = pledge_batch = None
            if unlock_codes:
                today = scope.cutoff.date()
                unlock_batch = CompanyRatioQueryDigest(raw, scope, "unlock", eligible_codes,
                    today, today + timedelta(days=self._event_policy.unlock_days))
            if pledge_codes:
                day = self.inputs.pledge_day(scope.identity)
                pledge_batch = CompanyRatioQueryDigest(raw, scope, "pledge", eligible_codes, day, day) if day else None
            ratio_codes = (unlock_codes if unlock_batch else set()) | (pledge_codes if pledge_batch else set())
            if ratio_codes:
                rows = raw.run("""SELECT c.code,d.source,d.source_key,d.record_hash FROM disclosure_codes c
                    CROSS JOIN disclosures d ON d.id=c.disclosure_id
                    WHERE c.code IN (SELECT value FROM json_each(?)) AND d.kind='announcement' AND d.published_at BETWEEN ? AND ?""",
                    (json.dumps(sorted(ratio_codes)), (scope.cutoff.date() - timedelta(days=365)).isoformat(), scope.cutoff.isoformat()))
                for row in rows:
                    material.append((row[0], row[1], row[2], row[3], None, 0, 0))
            if identities:
                check()
                # Evidence keys can belong to multiple sources. Supplying all sources
                # lets SQLite seek on the existing (source, source_key) index.
                evidence_rows = raw.run("""SELECT c.code,d.source,d.source_key,d.record_hash,d.body_hash,d.body_checked,d.body_retained
                    FROM disclosures d CROSS JOIN disclosure_codes c ON c.disclosure_id=d.id
                    WHERE d.source IN (SELECT DISTINCT source FROM disclosures)
                    AND d.source_key IN (SELECT value FROM json_each(?))""", (json.dumps(identities),))
                for index, row in enumerate(evidence_rows, 1):
                    if index % 512 == 0:
                        check()
                    if row[0] in eligible:
                        material.append((row[0], row[1], row[2], row[3], row[4].hex() if isinstance(row[4], bytes) else None, row[5], row[6]))
        structured = self.inputs.field_input_identity(scope.identity)
        unlock_observations = self._unlock_observations(scope, frozenset(retained_unlock_codes)) if retained_unlock_codes else ()
        financial_inputs: tuple[object, ...] = ()
        if financial_proofs or confirmation_codes:
            query = financial_query or ResolveCompanyFinancialScoringQuery(scope.cutoff)
            financial_inputs = (
                self.normalized.financial_observation_watermark(query, scope.codes, scope.cutoff),
                tuple((proof.original, proof.report_date, proof.checked_from, proof.checked_through,
                    proof.source_record_hash, proof.authority_evidence_hash.hex()) for proof in financial_proofs),
            )
        materials = frozenset(material)
        supplemental = ((unlock_observations,) if unlock_observations else ()) + financial_inputs
        if unlock_batch or pledge_batch:
            supplemental += (unlock_batch, pledge_batch)
        identity = CanonicalDigest((
            structured, coverage, tuple(sorted(materials, key=lambda row: (*row[:4], row[4] or "", *row[5:]))),
            publication.content_hash.hex() if publication is not None else None, *supplemental,
        ))
        return CompanyFieldWatermark(
            identity, CanonicalDigest((scope.cutoff, structured, financial_inputs)), publication, materials, frozenset(coverage),
            complete_markets, frozenset(confirmed) | unlock_codes | pledge_codes
            | {proof.original.codes[0] for proof in financial_proofs if proof.original.codes[0] in eligible},
            frozenset(unlock_observations),
            _RatioWatermark(unlock_batch, frozenset(unlock_codes)),
            _RatioWatermark(pledge_batch, frozenset(pledge_codes)),
        )

    def _unlock_observations(self, scope: CompanySyncRoundScope, codes: frozenset[str]) -> tuple[CompanyRatio, ...]:
        start = scope.cutoff.date()
        end = start + timedelta(days=min(180, self._event_policy.unlock_days))
        return tuple(
            ratio for ratio in self.inputs.ratios(scope.identity, "unlock")
            if ratio.code in codes and ratio.ratio_pct > 0 and start <= ratio.day <= end
        )

    @contextmanager
    def _session(self, path: Path, *, check: Callable[[], None], read_only: bool) -> Iterator[SQLiteConnection]:
        if self._io_budget is not None:
            check()
            with self._io_budget.session(path, SQLiteConnectionOptions(read_only=read_only), sqlite_policy=self._sqlite_policy) as connection:
                yield connection
            return
        def cancelled() -> bool:
            try:
                check()
            except CompanySyncInterrupted:
                return True
            return False
        check()
        try:
            with SQLiteSession(path, SQLiteConnectionOptions(read_only=read_only), sqlite_policy=self._sqlite_policy, cancel_requested=cancelled) as connection:
                yield connection
        except sqlite3.OperationalError as exc:
            if str(exc) == "interrupted":
                check()
            raise

    def prepare_local(self, scope: CompanySyncRoundScope, *, check: Callable[[], None], cancel_requested: Callable[[], bool],
        eligible_codes: tuple[str, ...], financial_query: StructuredCompanyQuery,
        row_cache: CompanyFactRowCache | None = None,
        expected_rules_hash: bytes | None = None,
        affected_codes: frozenset[str] | None = None,
        expected_publication: CompanyPublicationIdentity | None = None,
        observe_evidence: Callable[[str], None] | None = None,
    ) -> CompanySyncStepResult:
        check()
        if not eligible_codes:
            return CompanySyncStepResult(True, False, pending_count=None, gaps=("population_members_became_ineligible",))
        rules_hash = CompanyFieldProofRulesHash()
        if expected_rules_hash is not None and rules_hash != expected_rules_hash:
            raise CompanyPreparedRulesChanged()
        recovered = self.inputs.pending_recovered(scope.identity)
        annuals = self.inputs.annuals(scope.identity)
        unlock_by_code: dict[str, list[CompanyRatio]] = defaultdict(list)
        observations: tuple[CompanyFinancialSourceObservation, ...] = ()
        eligible = frozenset(eligible_codes)
        for ratio in self._unlock_observations(scope, eligible):
            unlock_by_code[ratio.code].append(ratio)
        with (
            self._session(self.material.path, check=check, read_only=True) as raw,
            self._session(self.facts.path, check=check, read_only=True) as formal,
            SQLiteTransaction(raw), SQLiteTransaction(formal),
        ):
            marker = formal.run("SELECT rules_hash FROM company_field_proof_rule WHERE singleton=1").fetchone()
            published_rules_hash = marker[0] if marker is not None else None
            published = ReadCompanyPublicationIdentity(formal)
            revalidate = published_rules_hash != rules_hash
            all_codes = eligible_codes
            if revalidate:
                all_codes = tuple(sorted(eligible | {row[0] for row in formal.run("SELECT code FROM company_facts")}))
            elif affected_codes is not None and published is not None and published == expected_publication:
                # Source writes mark both sides of moved links and reopened markets.
                # Include durable work even if the same material returned between reads.
                dirty = {row[0] for row in raw.run("SELECT code FROM company_dirty_codes")}
                selected = (affected_codes | dirty | {item.code for item in recovered}) & eligible
                if not selected:
                    return _field_result(formal, eligible_codes, 0, (), 0)
                all_codes = tuple(sorted(selected))
            facts, published_fields = ReadCompanyFactsWithFieldResults(formal, all_codes, row_cache=row_cache)
            # A manual supplement may postdate a resumed round. Compare each stored
            # fact, never the publication head or the later evidence adoption clock.
            newer = {fact.code for fact in facts if fact.published_at > scope.cutoff}
            if newer:
                if revalidate:
                    # A replacement rule requires a full proof pass at a current cutoff.
                    raise CompanyPreparedRulesChanged()
                all_codes = tuple(code for code in all_codes if code not in newer)
                if not all_codes:
                    return _field_result(formal, eligible_codes, 0, (), 0)
            selected_eligible = frozenset(all_codes) & eligible
            ratio_proofs: dict[str, list[CompanyRatioProof]] = defaultdict(list)
            for ratio_proof in PrepareCompanyRatioProofs(raw, scope, eligible_codes, selected_eligible,
                    unlock_days=self._event_policy.unlock_days, check=check, read_document=self._read_document):
                ratio_proofs[ratio_proof.code].append(ratio_proof)
            prior_ratios: dict[str, set[str]] = defaultdict(set)
            for code, policy in formal.run("""SELECT code,policy_id FROM company_input_receipt
                    WHERE outcome='field_attempted' AND (policy_id GLOB 'pledge_snapshot:*' OR policy_id GLOB 'unlock_window:*')"""):
                if code in selected_eligible:
                    prior_ratios[code].add("pledge" if policy.startswith("pledge_snapshot:") else "unlock")
            if self._financial_revision_proofs or CompanyFinancialConfirmationCodes(raw, scope.cutoff) & selected_eligible:
                observations = self.normalized.latest_financial_observations(financial_query, scope.codes, scope.cutoff)
            old = {fact.code: fact for fact in facts}
            signed_codes = {code for code, _ in CompanyAdmittedFinancialMaterials(formal)}
            fields_by_code: dict[str, list[CompanyFieldConclusion]] = defaultdict(list)
            for field in published_fields:
                fields_by_code[field.code].append(field)
            links_by_code: dict[str, list[CompanyPublishedEvidenceLink]] = defaultdict(list)
            for link in ReadCompanyDocumentLinks(formal, all_codes):
                links_by_code[link.code].append(link)
            admissions: dict[str, CompanyFinancialAdmission] = {}
            if observations:
                for admission in PrepareCompanyFinancialAdmissions(raw,
                    tuple(item for item in observations if item.financial.code in selected_eligible), scope.cutoff,
                    read_document=self._read_document, check=check, revision_proofs=self._financial_revision_proofs):
                    admissions[admission.report.code] = admission
            announcement_coverage = ReadCompanyAnnouncementCoverage(raw, formal, tuple(sorted(selected_eligible)),
                scope.cutoff, self.facts.extraction_hash, check)
            prepared = []
            for code in all_codes:
                check()
                fact = old.get(code)
                if fact is None:
                    fact = _unavailable(code, scope.cutoff)
                current_fields = fields_by_code.get(code, ())
                needs_recovery_reproof = any(field.applicable and field.value is not None and field.state != "verified"
                    and any(item.code == fact.code and item.source_key in event.evidence_ids for item in recovered
                        for event in fact.risk_events + fact.positive_events if event.event_id == field.event_id) for field in current_fields)
                proof = admissions.get(code)
                admitted = fact
                if code in signed_codes:
                    for report in dict.fromkeys((fact.financial, fact.latest_financial)):
                        if report is None:
                            continue
                        disputed = FindCompanyFinancialRevisionConflict(raw, formal, report, scope.cutoff)
                        if disputed is not None:
                            admitted = WithdrawCompanyFinancialValues(admitted, report, disputed.original_key, disputed.confirmed_fields, scope.cutoff)
                receipts: tuple[CompanyInputReceipt, ...] = ()
                if proof is not None:
                    admitted = ApplyCompanyFinancialAdmission(admitted, proof, scope.cutoff)
                    current = next((r for r in (admitted.financial, admitted.latest_financial)
                        if r is not None and r.report_date == proof.report.report_date), None)
                    if CompanyFinancialAdmissionMatches(proof, current):
                        if CompanyFinancialAdmissionNeedsReceipts(formal, proof, self.facts.extraction_hash):
                            receipts = CompanyFinancialAdmissionReceipts(proof, extraction_hash=self.facts.extraction_hash, published_at=scope.cutoff)
                        admitted = replace(admitted, review_reasons=tuple(r for r in admitted.review_reasons if not (
                            r.scope == "financial" and r.reason_code == "revision_pending" and r.evidence_id == proof.revision.original.identity)))
                if code in ratio_proofs or code in prior_ratios:
                    admitted, ratio_receipts = ApplyCompanyRatioProofs(formal, admitted,
                        tuple(ratio_proofs.get(code, ())), scope.cutoff, self.facts.extraction_hash,
                        frozenset(prior_ratios.get(code, ())))
                    receipts += ratio_receipts
                published_links = tuple(links_by_code.get(code, ()))
                item = PrepareCompanyIssuerInputs(raw, formal, admitted, cutoff=scope.cutoff,
                    extraction_hash=self.facts.extraction_hash, event_policy=self._event_policy,
                    read_document=self._read_document, check=check, revalidate=revalidate or needs_recovery_reproof, correct_measurements=code in eligible,
                    include_new_announcements=True, published_links=published_links, recovered=recovered,
                    annual_incomes=annuals, unlock_observations=tuple(unlock_by_code.get(code, ())),
                    field_rules_hash=rules_hash, announcement_coverage=announcement_coverage.get(code),
                    published_fields=PublishedCompanyFieldResults(code, published_rules_hash, published.extraction_hash if published else None, tuple(current_fields)))
                if receipts:
                    item = replace(item, receipts=(*item.receipts, *receipts))
                if observe_evidence is not None and (item.receipts or any(link not in published_links for link in item.links)):
                    observe_evidence(code)
                prepared.append(item)
        changed = self.normalized.publish_prepared(all_codes, tuple(item.facts for item in prepared),
            tuple(field for item in prepared for field in item.fields), tuple(receipt for item in prepared for receipt in item.receipts),
            tuple(link for item in prepared for link in item.links), scope.cutoff, field_rules_hash=rules_hash, row_cache=row_cache,
            sources=tuple(sorted({(receipt.source_key, receipt.source) for item in prepared for receipt in item.receipts}
                | {(link.link.evidence_id, link.source) for item in prepared for link in item.links})))
        self.inputs.acknowledge_recovered(scope.identity, tuple(item for item in recovered if item.code in selected_eligible))
        check()
        with (self._session(self.material.path, check=check, read_only=False) as raw,
            SQLiteTransaction(raw, immediate=True), self._session(self.facts.path, check=check, read_only=True) as formal,
            SQLiteTransaction(formal)):
            RegisterCompanyMaterialDependencies(raw, formal, tuple(item.facts for item in prepared), self.facts.extraction_hash,
                row_cache=row_cache)
            # Only acknowledge finished issuers after the formal receipt and dependency refresh.
            # The sync writer owns source changes until this transaction commits.
            # Retained documents from an earlier round may have no current dirty marker.
            MarkCompanyDirty(raw, tuple(item.facts.code for item in prepared if item.pending_retained))
            raw.run("DELETE FROM company_dirty_codes WHERE code IN (SELECT value FROM json_each(?))",
                    (json.dumps([item.facts.code for item in prepared if not item.pending_retained]),))
            return _field_result(formal, eligible_codes, len(prepared), changed, sum(item.pending_retained for item in prepared))


class _FieldProducer:
    def __init__(self, runtime: CompanySyncRuntime, monotonic: Callable[[], float], eligible_codes: tuple[str, ...],
        query: StructuredCompanyQuery,
    ) -> None:
        self._runtime, self._monotonic = runtime, monotonic
        self._eligible_codes = eligible_codes
        self._row_cache = CompanyFactRowCache(eligible_codes)
        self._financial_query = query
        self._prepared: CompanyFieldWatermark | None = None
        self._current: CompanyFieldWatermark | None = None
        self._confirmed: CompanyPublicationIdentity | None = None
        self._recheck_codes: frozenset[str] = frozenset()
        self._rules_hash = CompanyFieldProofRulesHash()
        self._rules_changed = False
        self._plan = CompanySyncPhasePlan(
            CompanySyncFamily.FIELDS, CanonicalDigest(("current_field_proof", self._rules_hash.hex())),
            refresh_on_input_change=True,
        )

    @property
    def rules_changed(self) -> bool:
        return self._rules_changed

    @property
    def plan(self) -> CompanySyncPhasePlan:
        return self._plan

    def state(self, scope: CompanySyncRoundScope) -> CompanySyncPhaseState:
        check = self._runtime._io_budget.check if self._runtime._io_budget is not None else lambda: None
        watermark = self._runtime.field_watermark(scope, self._eligible_codes, check, financial_query=self._financial_query)
        self._current = watermark
        return CompanySyncPhaseState(CanonicalDigest((scope, self._plan, watermark.identity)), False)

    def advance(self, scope: CompanySyncRoundScope, *, cancel_requested: Callable[[], bool], deadline: float) -> CompanySyncStepResult:
        def check() -> None:
            if cancel_requested() or self._monotonic() >= deadline:
                raise CompanySyncInterrupted("company_sync_local_preparation_interrupted")
        previous, current = self._prepared, self._current
        self._prepared = self._current = None
        # Preflight has a fixed journal key and runs without a preceding state() call.
        if current is None:
            current = self._runtime.field_watermark(scope, self._eligible_codes, check, financial_query=self._financial_query)
        affected = None
        if previous is not None and current.publication == self._confirmed:
            if previous.publication == current.publication or self._recheck_codes:
                affected = current.changed_issuers(previous, self._eligible_codes) | self._recheck_codes
        evidence_codes: set[str] = set()
        try:
            result = self._runtime.prepare_local(
                scope, check=check, cancel_requested=cancel_requested, eligible_codes=self._eligible_codes,
                financial_query=self._financial_query, row_cache=self._row_cache, affected_codes=affected,
                expected_publication=self._confirmed, expected_rules_hash=self._rules_hash,
                observe_evidence=evidence_codes.add,
            )
        except CompanyPreparedRulesChanged as exc:
            # Only a rejection before the first write has a known zero input count.
            # Leave issued requests and any prior unconfirmed counts intact.
            check()
            self._rules_changed = True
            return CompanySyncStepResult(False, True, deferred=True, failure=str(exc), gaps=(str(exc),))
        # A committed partial pass leaves its remaining issuers in company_dirty_codes.
        # Interrupted preparation never reaches this point and invalidates the baseline.
        if result.failure is None and not result.deferred:
            self._confirmed = self._runtime._read_publication_identity(self._runtime.facts.path)
            self._recheck_codes = frozenset(result.changed_codes)
            # A newly published receipt or link may enable a second proof without changing a fact.
            if self._confirmed != current.publication:
                self._recheck_codes |= evidence_codes
            self._prepared = current
        return result


def _unavailable(code: str, cutoff: datetime) -> CompanyFacts:
    return CompanyFacts(code, None, CompanyDataState.UNAVAILABLE, None, CompanyDataState.UNAVAILABLE, (), None, None,
        CompanyDataState.UNAVAILABLE, (), (), (), 0, None, None, CompanyDataState.UNAVAILABLE, cutoff, cutoff, latest_financial=None)


__all__ = [
    "CompanyFieldWatermark",
    "CompanySyncDatabases",
    "CompanySyncObservers",
    "CompanySyncPolicies",
    "CompanySyncRuntime",
    "CompanySyncSources",
]
