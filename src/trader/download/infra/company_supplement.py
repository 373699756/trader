"""Manual Company supplement. Only explicitly injected capabilities may request or publish anything."""

from __future__ import annotations

import sqlite3
from collections import Counter, defaultdict
from collections.abc import Callable
from concurrent.futures import CancelledError
from contextlib import nullcontext
from dataclasses import dataclass, replace
from datetime import datetime
from math import isfinite
from os.path import samestat
from pathlib import Path
from zoneinfo import ZoneInfo

from trader.download.application.company_financial_producer import ResolveCompanyFinancialScoringQuery
from trader.download.application.company_supplement import (
    CompanySupplementPlan,
    CompanySupplementResult,
    CompanySupplementTask,
    PlanCompanySupplement,
)
from trader.download.application.sync_data import DownloadExport
from trader.download.domain.company_document_links import CompanyPublishedEvidenceLink
from trader.download.domain.company_events import CompanyEventPolicy
from trader.download.domain.company_evidence import EvidenceMarket
from trader.download.domain.company_facts import CompanyFacts
from trader.download.domain.company_field_results import CompanyFieldConclusion
from trader.download.domain.company_financial_admission import (
    CompanyFinancialAdmission,
    CompanyQualifiedFinancialOriginal,
)
from trader.download.domain.company_normalization import ApplyCompanyFinancialAdmission
from trader.download.domain.company_source_records import CompanyFinancialField
from trader.download.domain.company_supplement import (
    LOCATABLE_FIELDS,
    CompanyLocationResult,
    CompanySupplementBlockers,
    MissingCompanyFinancialFields,
    VerifyCompanyLocations,
)
from trader.download.domain.company_sync import CompanySyncFamily, CompanySyncRoundIdentity, CompanySyncRoundScope
from trader.download.infra.company_document_link_rows import ReadCompanyDocumentLinks
from trader.download.infra.company_fact_rows import ReadCompanyFactRows
from trader.download.infra.company_facts_index import CompanyPublicationIdentity, ReadCompanyPublicationIdentity
from trader.download.infra.company_facts_protocol import CompanyExtractionHash
from trader.download.infra.company_facts_schema import COMPANY_FACTS_SCHEMA
from trader.download.infra.company_field_publication import CompanyFieldProofRulesHash
from trader.download.infra.company_field_recovery import RegisterCompanyMaterialDependencies
from trader.download.infra.company_field_result_rows import ReadCompanyFactsWithFieldResults
from trader.download.infra.company_financial_observations import ReadCompanyFinancialObservations
from trader.download.infra.company_financial_publication import (
    CompanyFinancialAdmissionMatches,
    CompanyFinancialAdmissionReceipts,
    CompanyFinancialConfirmationCodes,
    PrepareCompanyFinancialAdmissions,
)
from trader.download.infra.company_normalized_index import (
    ReadClosedCompanyFinancialObservations,
    SQLiteCompanyNormalizedIndex,
)
from trader.download.infra.company_source_schema import COMPANY_SOURCE_SCHEMA
from trader.download.infra.company_supplement_candidates import CompanyCandidateReview
from trader.download.infra.company_sync_journal import COMPANY_SYNC_JOURNAL_SCHEMA, ReadCompanySyncActivePlan
from trader.infra.openai.candidates import CandidateExtractor
from trader.infra.process_lock import ProcessLock, ProcessLockError
from trader.infra.settings.data_paths import DataPaths
from trader.infra.sqlite_connection import (
    EnsureSQLiteSchema,
    SQLiteConnection,
    SQLiteConnectionOptions,
    SQLiteSession,
    SQLiteTransaction,
)
from trader.infra.sqlite_policy import SQLiteIoPolicy
from trader.infra.sqlite_publication import VerifySQLiteFile

_ZONE = ZoneInfo("Asia/Shanghai")
_READ_ONLY = SQLiteConnectionOptions(read_only=True, query_only=True)


@dataclass(frozen=True, slots=True)
class _Approval:
    task: CompanySupplementTask
    cutoff: datetime
    body_hash: bytes
    proof: CompanyFinancialAdmission
    fields: tuple[CompanyFinancialField, ...]
    locations: CompanyLocationResult | None


def _plan(
    journal: SQLiteConnection, source: SQLiteConnection, formal: SQLiteConnection,
    event_policy: CompanyEventPolicy, observed_at: datetime,
) -> tuple[CompanyPublicationIdentity, CompanySyncRoundScope, CompanySupplementPlan]:
    EnsureSQLiteSchema(journal, COMPANY_SYNC_JOURNAL_SCHEMA, exact=True)
    EnsureSQLiteSchema(source, COMPANY_SOURCE_SCHEMA, exact=True)
    EnsureSQLiteSchema(formal, COMPANY_FACTS_SCHEMA, exact=True)
    identity = ReadCompanyPublicationIdentity(formal)
    if identity is None or identity.published_at > observed_at or identity.extraction_hash != CompanyExtractionHash(event_policy):
        raise ValueError("company_supplement_publication_unverified")
    active = ReadCompanySyncActivePlan(journal)
    if active is None:
        raise ValueError("company_supplement_scope_missing")
    round_id, scope, plans, _ = active
    if round_id != CompanySyncRoundIdentity(scope, plans) or CompanySyncFamily.FINANCIAL not in scope.families:
        raise ValueError("company_supplement_scope_unverified")
    financial = next(plan for plan in plans if plan.family is CompanySyncFamily.FINANCIAL)
    query = ResolveCompanyFinancialScoringQuery(scope.cutoff, financial)
    codes = scope.codes
    population = tuple(fact for offset in range(0, len(codes), 512)
                       for fact in ReadCompanyFactRows(formal, codes[offset:offset + 512]))
    if tuple(item.code for item in population) != codes:
        raise ValueError("company_supplement_population_incomplete")
    observations = ReadClosedCompanyFinancialObservations(source, query, codes, scope.cutoff)
    # Retained rows can disprove the current version, but cannot supply a value absent from this round.
    current = {item.business_key: item.record_hash for item in observations}
    conflicts = tuple(item for item in ReadCompanyFinancialObservations(source, codes)
                      if item.business_key in current and item.record_hash != current[item.business_key]) if current else ()
    return identity, scope, PlanCompanySupplement(population, observations + conflicts, scope.cutoff, observed_at)


def _accept(
    task: CompanySupplementTask, proof: CompanyFinancialAdmission, cutoff: datetime,
) -> tuple[CompanyFacts, tuple[CompanyFinancialField, ...]] | None:
    facts = ApplyCompanyFinancialAdmission(task.issuer, proof, cutoff)
    if not CompanyFinancialAdmissionMatches(proof, facts.latest_financial):
        return None
    still_missing = MissingCompanyFinancialFields(facts.latest_financial)
    fields = tuple(field for field in task.fields if field not in still_missing)
    return (facts, fields) if fields else None


def _combined(
    task: CompanySupplementTask, original: CompanyQualifiedFinancialOriginal,
    local: CompanyFinancialAdmission | None, locations: CompanyLocationResult | None, cutoff: datetime,
) -> CompanyFinancialAdmission | None:
    if locations is None:
        return local
    missing = MissingCompanyFinancialFields(local.report if local else None)
    located = VerifyCompanyLocations(
        original, locations, tuple(field for field in task.fields if field in missing), cutoff,
    )
    if located is None or local is None:
        return located
    return replace(local, report=replace(
        local.report,
        book_value_per_share=(located.report.book_value_per_share if local.report.book_value_per_share is None
                              else local.report.book_value_per_share),
        revenue_growth_pct=(located.report.revenue_growth_pct if local.report.revenue_growth_pct is None
                            else local.report.revenue_growth_pct),
    ))


def _read_originals(
    source: SQLiteConnection, tasks: tuple[CompanySupplementTask, ...], cutoff: datetime,
    read_document: Callable[[bytes], str], check: Callable[[], None], confirmation_codes: frozenset[str],
) -> tuple[dict[str, CompanyQualifiedFinancialOriginal], dict[str, CompanyFinancialAdmission]]:
    originals: list[CompanyQualifiedFinancialOriginal] = []
    admissions = PrepareCompanyFinancialAdmissions(
        source, tuple(task.observation for task in tasks), cutoff,
        read_document=read_document, check=check, observe_original=originals.append,
        confirmation_codes=confirmation_codes,
    )
    return ({item.supplier.financial.code: item for item in originals}, {item.report.code: item for item in admissions})


def _ready_to_publish(
    publisher: SQLiteCompanyNormalizedIndex, formal: SQLiteConnection, expected: CompanyPublicationIdentity, rules: bytes,
) -> bool:
    marker = formal.run("SELECT rules_hash FROM company_field_proof_rule WHERE singleton=1").fetchone()
    return (ReadCompanyPublicationIdentity(formal) == expected and marker is not None and marker[0] == rules
            and CompanyFieldProofRulesHash() == rules and not publisher.has_pending_publication())


def _publish(
    publisher: SQLiteCompanyNormalizedIndex, paths: DataPaths, sqlite_policy: SQLiteIoPolicy,
    source: SQLiteConnection, formal: SQLiteConnection, expected: CompanyPublicationIdentity, rules: bytes,
    scope: CompanySyncRoundScope,
    approvals: list[_Approval], adopted_at: datetime, read_document: Callable[[bytes], str],
    check: Callable[[], None],
) -> CompanyPublicationIdentity | None:
    """While holding the ordinary Company writer lock, re-read every original and its current parent."""
    prepared: list[CompanyFacts] = []
    proofs: list[CompanyFinancialAdmission] = []
    codes = tuple(sorted(approval.task.issuer.code for approval in approvals))
    with SQLiteTransaction(source), SQLiteTransaction(formal):
        if not _ready_to_publish(publisher, formal, expected, rules):
            return None
        previous, fields = ReadCompanyFactsWithFieldResults(formal, codes)
        if previous != tuple(sorted((item.task.issuer for item in approvals), key=lambda item: item.code)):
            return None
        current = PlanCompanySupplement(previous, ReadCompanyFinancialObservations(source, codes),
                                        scope.cutoff, adopted_at)
        if set(current.tasks) != {approval.task for approval in approvals}:
            return None
        confirmations = {cutoff: CompanyFinancialConfirmationCodes(source, cutoff)
                         for cutoff in {item.cutoff for item in approvals}}
        links = ReadCompanyDocumentLinks(formal, codes)
        for item in approvals:
            check()
            code = item.task.issuer.code
            originals, found = _read_originals(source, (item.task,), item.cutoff, read_document, check,
                                               confirmations[item.cutoff])
            original = originals.get(code)
            if original is None or original.body_hash != item.body_hash:
                return None
            proof = _combined(item.task, original, found.get(code), item.locations, item.cutoff)
            if proof is None or proof != item.proof:
                return None
            accepted = _accept(item.task, proof, item.cutoff)
            if accepted is None or accepted[1] != item.fields:
                return None
            prepared.append(replace(accepted[0], published_at=adopted_at))
            proofs.append(proof)
    return CommitCompanyFinancialSupplements(
        publisher, paths, sqlite_policy, formal, expected, rules, prepared, proofs, fields, links, adopted_at, check,
    )


def CommitCompanyFinancialSupplements(
    publisher: SQLiteCompanyNormalizedIndex, paths: DataPaths, sqlite_policy: SQLiteIoPolicy,
    formal: SQLiteConnection, expected: CompanyPublicationIdentity, rules: bytes,
    prepared: list[CompanyFacts], proofs: list[CompanyFinancialAdmission],
    fields: tuple[CompanyFieldConclusion, ...], links: tuple[CompanyPublishedEvidenceLink, ...],
    adopted_at: datetime, check: Callable[[], None],
) -> CompanyPublicationIdentity:
    """Seal verified changes under the caller's Company writer lock and register their material dependencies."""
    codes = tuple(sorted(item.code for item in prepared))
    if (not codes or len(set(codes)) != len(codes) or not _ready_to_publish(publisher, formal, expected, rules)
        or len(proofs) != len(codes) or any(not CompanyFinancialAdmissionMatches(proof, fact.latest_financial)
                                             for proof, fact in zip(proofs, prepared, strict=True))):
        raise ValueError("company_supplement_publication_mismatch")
    receipts = tuple(receipt for proof in proofs for receipt in CompanyFinancialAdmissionReceipts(
        proof, extraction_hash=expected.extraction_hash, published_at=adopted_at,
    ))
    check()
    publisher.publish_prepared(
        codes, tuple(sorted(prepared, key=lambda item: item.code)), fields, receipts, links, adopted_at,
        field_rules_hash=rules, sources=tuple(sorted({(item.source_key, item.source) for item in receipts})),
    )
    with (SQLiteSession(paths.company_sources, sqlite_policy=sqlite_policy) as dependencies,
          SQLiteTransaction(dependencies, immediate=True), SQLiteTransaction(formal)):
        committed = ReadCompanyPublicationIdentity(formal)
        if (committed is None or committed.content_hash == expected.content_hash
                or committed.extraction_hash != expected.extraction_hash or committed.published_at < adopted_at):
            raise ValueError("company_supplement_publication_mismatch")
        registered = ReadCompanyFactRows(formal, codes)
        if len(registered) != len(prepared) or any(
            not CompanyFinancialAdmissionMatches(proof, fact.latest_financial)
            for proof, fact in zip(sorted(proofs, key=lambda item: item.report.code), registered, strict=True)
        ):
            raise ValueError("company_supplement_publication_mismatch")
        RegisterCompanyMaterialDependencies(dependencies, formal, registered, expected.extraction_hash)
    return committed


def _export_publication(
    result: CompanySupplementResult, publication: CompanyPublicationIdentity, export: Callable[[str], DownloadExport],
    cancel_requested: Callable[[], bool], monotonic: Callable[[], float], deadline: float,
) -> CompanySupplementResult:
    """A failed share refresh must not erase the count already verified in the formal publication."""
    try:
        if cancel_requested():
            raise InterruptedError("company_supplement_export_cancelled")
        if monotonic() >= deadline:
            raise TimeoutError("company_supplement_export_timeout")
        exported = export(publication.content_hash.hex())
        if not isinstance(exported, DownloadExport) or exported.company_published_at != publication.published_at:
            raise ValueError("company_supplement_export_publication_mismatch")
    except (CancelledError, InterruptedError):
        failure = "shared_export_timeout" if not cancel_requested() and monotonic() >= deadline else "shared_export_cancelled"
    except TimeoutError:
        failure = "shared_export_timeout"
    except (OSError, RuntimeError, ValueError, OverflowError, sqlite3.Error):
        failure = "shared_export_failed"
    else:
        return replace(result, export=exported)
    reasons = Counter(dict(result.reasons))
    reasons[failure] += 1
    return replace(result, reasons=tuple(sorted(reasons.items())), export_failed=True)


def RunCompanySupplement(
    *, paths: DataPaths, event_policy: CompanyEventPolicy, sqlite_policy: SQLiteIoPolicy,
    read_document: Callable[[bytes], str], now: Callable[[], datetime], monotonic: Callable[[], float],
    deadline: float, cancel_requested: Callable[[], bool], manual_run: str = "",
    extractor: CandidateExtractor | None = None, checkpoint: Path | None = None,
    publisher: SQLiteCompanyNormalizedIndex | None = None,
    export: Callable[[str], DownloadExport] | None = None,
) -> CompanySupplementResult:
    """Read-only by default. Publishing and manual extraction require separate capabilities."""
    def stopped() -> bool:
        return cancel_requested() or monotonic() >= deadline

    def check() -> None:
        if stopped():
            raise InterruptedError("company_supplement_interrupted")

    if not isfinite(deadline):
        raise ValueError("company_supplement_deadline_required")
    # A locator may consume its entire allowance. Leave time for checking originals again and committing.
    review_deadline = deadline
    if publisher is not None:
        review_deadline -= min(30.0, max(0.0, deadline - monotonic()) / 4)
    if export is not None and publisher is None:
        raise ValueError("company_supplement_export_requires_publisher")
    if publisher is not None and (publisher.path.resolve() != paths.company_sources.resolve()
                                  or publisher.formal_path.resolve() != paths.company.resolve()):
        raise ValueError("company_supplement_publisher_mismatch")
    if extractor is not None and (checkpoint is None or checkpoint.suffix != ".json"):
        raise ValueError("company_supplement_checkpoint_required")
    observed_at = now()
    if observed_at.utcoffset() is None:
        raise ValueError("company_supplement_cutoff_invalid")
    observed_at = observed_at.astimezone(_ZONE)
    source_file = paths.company_sources.stat()
    journal_file = paths.company_sync.stat()
    lock_file = paths.company_raw / "evidence.lock"
    export_head: CompanyPublicationIdentity | None = None
    preflight = ProcessLock(lock_file, label="manual company supplement") if publisher is not None else nullcontext()
    with preflight:
        initial = VerifySQLiteFile(paths.company, sqlite_policy=sqlite_policy, check=check, file_only=True)
    manual_lock = (ProcessLock(paths.company_raw / "supplement.lock", label="manual company supplement")
                   if publisher is not None else nullcontext())
    with (manual_lock,
          SQLiteSession(paths.company_sync, _READ_ONLY, sqlite_policy=sqlite_policy, cancel_requested=stopped) as journal,
          SQLiteSession(paths.company_sources, _READ_ONLY, sqlite_policy=sqlite_policy, cancel_requested=stopped) as source,
          SQLiteSession(paths.company, _READ_ONLY, sqlite_policy=sqlite_policy, cancel_requested=stopped) as formal):
        generation = source.run("PRAGMA data_version").require_one()[0]
        journal_generation = journal.run("PRAGMA data_version").require_one()[0]
        with SQLiteTransaction(journal), SQLiteTransaction(source), SQLiteTransaction(formal):
            identity, scope, plan = _plan(journal, source, formal, event_policy, observed_at)
            seal = VerifySQLiteFile(paths.company, sqlite_policy=sqlite_policy, check=check, file_only=True, previous=initial)
            # Opening an ordinary WAL database can create a zero-length coordination file.
            if (not samestat(journal_file, paths.company_sync.stat()) or not samestat(source_file, paths.company_sources.stat())
                or initial.fingerprint != seal.fingerprint
                or initial.receipt != seal.receipt or initial.database != seal.database
                or initial.fingerprint.wal_size and initial.wal != seal.wal):
                raise ValueError("company_supplement_publication_changed")
            windows = {market: datetime.fromisoformat(stamp) for market, stamp in source.run(
                """SELECT market,MAX(checked_at) FROM coverage WHERE end_date=? AND checked_at<=? GROUP BY market""",
                (scope.cutoff.date().isoformat(), scope.cutoff.isoformat()),
            )}

        def unchanged() -> bool:
            return (samestat(source_file, paths.company_sources.stat())
                    and samestat(journal_file, paths.company_sync.stat())
                    and journal.run("PRAGMA data_version").require_one()[0] == journal_generation
                    and source.run("PRAGMA data_version").require_one()[0] == generation
                    and VerifySQLiteFile(paths.company, sqlite_policy=sqlite_policy, check=check,
                                         file_only=True, previous=seal) == seal)

        rules = CompanyFieldProofRulesHash()
        reasons: Counter[str] = Counter(dict(plan.reasons))
        pending = sum(count for _, count in plan.gaps)
        if publisher is not None:
            # Check the writer and applicable proof rules before paying for an unusable answer.
            with ProcessLock(lock_file, label="manual company supplement"), SQLiteTransaction(formal):
                if not unchanged() or not _ready_to_publish(publisher, formal, identity, rules):
                    reasons["publication_recheck_required"] += pending or 1
                    return CompanySupplementResult(
                        len(scope.codes), plan.gaps, 0, 0, 0, 0, pending, tuple(sorted(reasons.items())),
                    )
        review = (CompanyCandidateReview(extractor, manual_run, checkpoint, rules)
                  if extractor is not None and checkpoint is not None else None)
        groups: dict[datetime, list[CompanySupplementTask]] = defaultdict(list)
        for task in plan.tasks:
            cutoff = windows.get(EvidenceMarket(task.issuer.code))
            if cutoff is None or cutoff < max(task.issuer.published_at, task.observation.observed_at):
                reasons["revision_window_unverified"] += len(task.fields)
            else:
                groups[cutoff].append(task)
        python_resolved = requests = cost = published = 0
        approved: list[_Approval] = []
        block_requests = False
        for cutoff, tasks in groups.items():
            confirmation_codes = CompanyFinancialConfirmationCodes(source, cutoff)
            for offset in range(0, len(tasks), 8):
                check()
                batch = tuple(tasks[offset:offset + 8])
                with SQLiteTransaction(source):
                    originals, local = _read_originals(source, batch, cutoff, read_document, check, confirmation_codes)
                # Only the manual run is serialized. The extractor holds neither a transaction nor the Company writer.
                for task in batch:
                    check()
                    code = task.issuer.code
                    original = originals.get(code)
                    if original is None:
                        reasons["original_or_revision_unverified"] += len(task.fields)
                        continue
                    proof = local.get(code)
                    accepted = _accept(task, proof, cutoff) if proof else None
                    resolved = accepted[1] if accepted else ()
                    python_resolved += len(resolved)
                    remaining = tuple(field for field in task.fields if field not in resolved)
                    blocked = dict(CompanySupplementBlockers(original, remaining))
                    reasons.update(blocked.values())
                    remaining = tuple(field for field in remaining if field not in blocked)
                    wanted = tuple(field for field in remaining if field in LOCATABLE_FIELDS)
                    locations = None
                    awaiting_retry = bool(wanted)
                    if wanted and review is not None and not block_requests and monotonic() >= review_deadline:
                        reasons["deadline"] += len(wanted)
                        block_requests = True
                    if wanted and review is not None and not block_requests and unchanged():
                        attempt = review.locate(original, wanted, now(), review_deadline)
                        requests += attempt.attempts
                        cost += attempt.cost_nusd
                        if attempt.incomplete_usage:
                            reasons["usage_unconfirmed"] += 1
                        block_requests = attempt.stop
                        reasons.update(attempt.reasons)
                        awaiting_retry = attempt.awaiting_retry
                        if attempt.result is not None:
                            candidate = _combined(task, original, proof, attempt.result, cutoff)
                            if candidate is not None and (confirmed := _accept(task, candidate, cutoff)) is not None:
                                proof, accepted, locations = candidate, confirmed, attempt.result
                            else:
                                reasons["candidate_unverified"] += len(attempt.result.locations)
                    elif wanted:
                        reasons["requests_stopped" if block_requests else "local_only"] += len(wanted)
                    for field in remaining:
                        if field not in wanted:
                            is_null = any(item.field == field for item in task.observation.missing_fields)
                            reasons["source_null" if is_null else "extraction_unverified"] += 1
                    if proof is not None and accepted is not None:
                        # A partial publication would move this issuer beyond the verified revision window.
                        if awaiting_retry and publisher is not None:
                            reasons["publication_deferred"] += len(accepted[1])
                            continue
                        approved.append(_Approval(task, cutoff, original.body_hash, proof, accepted[1], locations))
        if publisher is not None and (approved or export is not None):
            try:
                lock = ProcessLock(lock_file, label="manual company supplement")
                lock.acquire()
            except ProcessLockError:
                reasons["company_lock_busy"] += 1
            else:
                try:
                    adopted_at = now()
                    same_day = (scope.cutoff.astimezone(_ZONE).date() == observed_at.date()
                                and adopted_at >= observed_at and adopted_at.astimezone(_ZONE).date() == observed_at.date())
                    if same_day and unchanged():
                        if approved:
                            export_head = _publish(
                                publisher, paths, sqlite_policy, source, formal, identity, rules, scope, approved,
                                adopted_at, read_document, check,
                            )
                            if export_head is not None:
                                published = sum(len(item.fields) for item in approved)
                        elif _ready_to_publish(publisher, formal, identity, rules):
                            # A previous run may have committed successfully but failed to install the share.
                            export_head = identity
                    if approved and not published:
                        reasons["publication_recheck_required"] += sum(len(item.fields) for item in approved)
                        VerifySQLiteFile(paths.company, sqlite_policy=sqlite_policy, check=check, file_only=True)
                        with (SQLiteSession(paths.company_sync, _READ_ONLY, sqlite_policy=sqlite_policy,
                                            cancel_requested=stopped) as active,
                              SQLiteSession(paths.company_sources, _READ_ONLY, sqlite_policy=sqlite_policy,
                                            cancel_requested=stopped) as latest,
                              SQLiteSession(paths.company, _READ_ONLY, sqlite_policy=sqlite_policy,
                                            cancel_requested=stopped) as head,
                              SQLiteTransaction(active), SQLiteTransaction(latest), SQLiteTransaction(head)):
                            _, scope, plan = _plan(active, latest, head, event_policy, adopted_at)
                            pending = sum(count for _, count in plan.gaps)
                            reasons.update(dict(plan.reasons))
                            python_resolved = 0
                    elif same_day and export_head is None:
                        reasons["publication_recheck_required"] += 1
                    if not same_day:
                        reasons.setdefault("daily_sync_required", 1)
                finally:
                    lock.release()
        elif approved:
            reasons["publication_disabled"] += sum(len(item.fields) for item in approved)
    result = CompanySupplementResult(len(scope.codes), plan.gaps, python_resolved, requests, cost, published,
                                     pending - published, tuple(sorted(reasons.items())))
    if export is not None and export_head is not None:
        return _export_publication(result, export_head, export, cancel_requested, monotonic, deadline)
    return result


__all__ = ["CommitCompanyFinancialSupplements", "RunCompanySupplement"]
