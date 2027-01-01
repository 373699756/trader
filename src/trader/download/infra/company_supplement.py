"""Manual Company supplement. Only explicitly injected capabilities may request or publish anything."""

from __future__ import annotations

from collections import Counter, defaultdict
from collections.abc import Callable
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
from trader.download.domain.company_events import CompanyEventPolicy
from trader.download.domain.company_evidence import EvidenceMarket
from trader.download.domain.company_facts import CompanyFacts
from trader.download.domain.company_financial_admission import CompanyFinancialAdmission, CompanyQualifiedFinancialOriginal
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
from trader.infra.process_lock import ProcessLock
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


def _publish(
    publisher: SQLiteCompanyNormalizedIndex, paths: DataPaths, sqlite_policy: SQLiteIoPolicy,
    source: SQLiteConnection, formal: SQLiteConnection, expected: CompanyPublicationIdentity, rules: bytes,
    scope: CompanySyncRoundScope,
    approvals: list[_Approval], adopted_at: datetime, read_document: Callable[[bytes], str],
    check: Callable[[], None],
) -> int:
    """While holding the ordinary Company writer lock, re-read every original and its current parent."""
    prepared: list[CompanyFacts] = []
    proofs: list[CompanyFinancialAdmission] = []
    codes = tuple(sorted(approval.task.issuer.code for approval in approvals))
    with SQLiteTransaction(source), SQLiteTransaction(formal):
        marker = formal.run("SELECT rules_hash FROM company_field_proof_rule WHERE singleton=1").fetchone()
        if (ReadCompanyPublicationIdentity(formal) != expected or marker is None or marker[0] != rules
            or CompanyFieldProofRulesHash() != rules or publisher.has_pending_publication()):
            return 0
        previous, fields = ReadCompanyFactsWithFieldResults(formal, codes)
        if previous != tuple(sorted((item.task.issuer for item in approvals), key=lambda item: item.code)):
            return 0
        current = PlanCompanySupplement(previous, ReadCompanyFinancialObservations(source, codes),
                                        scope.cutoff, adopted_at)
        if set(current.tasks) != {approval.task for approval in approvals}:
            return 0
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
                return 0
            proof = _combined(item.task, original, found.get(code), item.locations, item.cutoff)
            if proof is None or proof != item.proof:
                return 0
            accepted = _accept(item.task, proof, item.cutoff)
            if accepted is None or accepted[1] != item.fields:
                return 0
            prepared.append(replace(accepted[0], published_at=adopted_at))
            proofs.append(proof)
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
        registered = ReadCompanyFactRows(formal, codes)
        if len(registered) != len(prepared) or any(
            not CompanyFinancialAdmissionMatches(proof, fact.latest_financial)
            for proof, fact in zip(sorted(proofs, key=lambda item: item.report.code), registered, strict=True)
        ):
            raise ValueError("company_supplement_publication_mismatch")
        RegisterCompanyMaterialDependencies(dependencies, formal, registered, expected.extraction_hash)
    return sum(len(item.fields) for item in approvals)


def RunCompanySupplement(
    *, paths: DataPaths, event_policy: CompanyEventPolicy, sqlite_policy: SQLiteIoPolicy,
    read_document: Callable[[bytes], str], now: Callable[[], datetime], monotonic: Callable[[], float],
    deadline: float, cancel_requested: Callable[[], bool], manual_run: str = "",
    extractor: CandidateExtractor | None = None, checkpoint: Path | None = None,
    publisher: SQLiteCompanyNormalizedIndex | None = None,
) -> CompanySupplementResult:
    """Read-only by default. An isolated publisher and manual extractor are separate capabilities."""
    def stopped() -> bool:
        return cancel_requested() or monotonic() >= deadline

    def check() -> None:
        if stopped():
            raise InterruptedError("company_supplement_interrupted")

    if not isfinite(deadline):
        raise ValueError("company_supplement_deadline_required")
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
    initial = VerifySQLiteFile(paths.company, sqlite_policy=sqlite_policy, check=check, file_only=True)
    with (SQLiteSession(paths.company_sync, _READ_ONLY, sqlite_policy=sqlite_policy, cancel_requested=stopped) as journal,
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
        review = (CompanyCandidateReview(extractor, manual_run, checkpoint, rules)
                  if extractor is not None and checkpoint is not None else None)
        reasons: Counter[str] = Counter(dict(plan.reasons))
        groups: dict[datetime, list[CompanySupplementTask]] = defaultdict(list)
        for task in plan.tasks:
            cutoff = windows.get(EvidenceMarket(task.issuer.code))
            if cutoff is None or cutoff < max(task.issuer.published_at, task.observation.observed_at):
                reasons["revision_window_unverified"] += len(task.fields)
            else:
                groups[cutoff].append(task)
        pending = sum(count for _, count in plan.gaps)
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
                # The extractor never owns a database transaction or a publication lock.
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
                    if wanted and review is not None and not block_requests and unchanged():
                        attempt = review.locate(original, wanted, now(), deadline)
                        requests += attempt.attempts
                        cost += attempt.cost_nusd
                        if attempt.incomplete_usage:
                            reasons["usage_unconfirmed"] += 1
                        block_requests = attempt.stop
                        reasons.update(attempt.reasons)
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
                        approved.append(_Approval(task, cutoff, original.body_hash, proof, accepted[1], locations))
        if approved and publisher is not None:
            with ProcessLock(paths.company_raw / "evidence.lock", label="manual company supplement"):
                adopted_at = now()
                if adopted_at >= observed_at and adopted_at.astimezone(_ZONE).date() == observed_at.date() and unchanged():
                    published = _publish(publisher, paths, sqlite_policy, source, formal, identity, rules, scope, approved,
                                         adopted_at, read_document, check)
                if not published:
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
        elif approved:
            reasons["publication_disabled"] += sum(len(item.fields) for item in approved)
        return CompanySupplementResult(len(scope.codes), plan.gaps, python_resolved, requests, cost, published,
                                       pending - published, tuple(sorted(reasons.items())))


__all__ = ["RunCompanySupplement"]
