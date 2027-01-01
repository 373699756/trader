"""Replay daily financial dispatch decisions on one sealed, external Company snapshot."""

from __future__ import annotations

import argparse
import hashlib
import json
import sqlite3
import time
from collections.abc import Callable
from contextlib import ExitStack
from dataclasses import dataclass
from datetime import date, timedelta
from pathlib import Path

from scripts.core.contracts import ToolOutcome
from scripts.core.paths import PROJECT_ROOT
from scripts.download.projection import ExternalProjectionPath
from trader.bootstrap import BuildSQLitePolicy
from trader.download.application.company_financial_producer import ResolveCompanyFinancialScoringQuery
from trader.download.domain.company_evidence import CompanyLatestFinancialQuery, DisclosurePartition, EvidenceMarket, Market
from trader.download.domain.company_source_records import CompanyFinancialSourceObservation
from trader.download.domain.company_sync import CompanySyncFamily, CompanySyncRoundIdentity, CompanySyncRoundScope
from trader.download.infra.company_announcement_preparation import IsCompanyAnnouncementDirectoryComplete
from trader.download.infra.company_facts_index import ReadCompanyPublicationIdentity
from trader.download.infra.company_facts_protocol import CompanyExtractionHash, DecodeCompanyDate
from trader.download.infra.company_facts_schema import COMPANY_FACTS_SCHEMA
from trader.download.infra.company_financial_document_work import CompanyFinancialDocumentWork
from trader.download.infra.company_financial_input_use import (
    CompanyFinancialOnlyReportPeriod,
    ReadUnusedCompanyFinancialInputs,
    ReadUnusedCompanyFinancialTargets,
)
from trader.download.infra.company_financial_observations import ReadRoundCompanyFinancialBatch
from trader.download.infra.company_financial_series import CompanyLatestFinancialScope, ReadCompanyLatestFinancialSeries
from trader.download.infra.company_normalized_index import HasCompanyNormalizationReceipt, ReadClosedCompanyFinancialObservations
from trader.download.infra.company_source_schema import COMPANY_SOURCE_SCHEMA
from trader.download.infra.company_sync_inputs import ReadCompanyLatestAnnouncementWindow
from trader.download.infra.company_sync_journal import COMPANY_SYNC_JOURNAL_SCHEMA, ReadCompanySyncActivePlan
from trader.infra.regular_file import OpenRegularFile
from trader.infra.serialization.canonical_codec import CanonicalDigest
from trader.infra.settings import LoadRuntimeSettings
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
from trader.recommendation.infra.settings.loading import LoadStrategySettings

_FROZEN = SQLiteConnectionOptions(read_only=True, query_only=True, immutable=True)


class CompanyReplayDatabaseError(RuntimeError):
    """Public failure category for an unreadable or incompatible replay database."""


@dataclass(frozen=True, slots=True)
class _Inventory:
    registered: frozenset[int]
    pending: frozenset[int]
    daily: frozenset[int]
    targets: tuple[CompanyFinancialSourceObservation, ...]
    older_targets: frozenset[str]
    unchecked: int


@dataclass(frozen=True, slots=True)
class _Deferred:
    documents: frozenset[int]
    targets: frozenset[str]


def _check_static(paths: DataPaths) -> None:
    for database in (paths.company_sources, paths.company, paths.company_sync):
        if database.parent.is_symlink() or database.is_symlink() or database.stat().st_nlink != 1:
            raise ValueError("company_replay_unsafe_copy")
        for suffix in ("-wal", "-journal"):
            sidecar = Path(f"{database}{suffix}")
            if sidecar.is_symlink() or sidecar.exists() and (not sidecar.is_file() or sidecar.stat().st_size):
                raise ValueError("company_replay_checkpoint_required")


def _fingerprint(paths: DataPaths, sqlite_policy: SQLiteIoPolicy, check: Callable[[], None]) -> str:
    _check_static(paths)
    seal = VerifySQLiteFile(paths.company, sqlite_policy=sqlite_policy, check=check, file_only=True)
    hashes = [seal.fingerprint.database_sha256]
    for path in (paths.company_sources, paths.company_sync):
        digest = hashlib.sha256()
        with OpenRegularFile(path, maximum_bytes=4 * 1024**3, check=check) as stream:
            while block := stream.read(1024**2):
                digest.update(block)
        hashes.append(digest.hexdigest())
    return CanonicalDigest(hashes)


def _inventory(
    raw: SQLiteConnection, formal: SQLiteConnection, scope: CompanySyncRoundScope,
    starts: dict[Market, date], targets: tuple[CompanyFinancialSourceObservation, ...],
) -> _Inventory:
    codes = json.dumps(scope.codes)
    latest = {code: DecodeCompanyDate(period) for code, period in formal.run(
        "SELECT l.code,l.report_date FROM json_each(?) selected JOIN company_latest_financial l ON l.code=selected.value",
        (codes,),
    )}
    older = frozenset(item.financial.code for item in targets
                      if (period := latest.get(item.financial.code)) is not None and item.financial.report_date < period)
    registered: set[int] = set()
    pending: set[int] = set()
    daily: set[int] = set()
    unchecked = 0
    # This is the population before priority, cooldown or material availability
    # checks. A row in the directory alone is never a document requirement.
    rows = raw.run(
        """SELECT d.id,d.title,d.body_checked,d.published_at,c.code FROM company_document_requirements q
           CROSS JOIN disclosures d ON d.id=q.disclosure_id CROSS JOIN disclosure_codes c ON c.disclosure_id=d.id
           WHERE d.source='cninfo' AND d.kind='announcement' AND d.published_at BETWEEN ? AND ?
           AND c.code IN (SELECT value FROM json_each(?))
           AND (SELECT COUNT(*) FROM disclosure_codes m WHERE m.disclosure_id=d.id)=1""",
        ((scope.cutoff.date() - timedelta(days=365)).isoformat(), scope.cutoff.isoformat(), codes),
    )
    for identity, title, checked, published, code in rows:
        unchecked += int(not checked)
        if CompanyFinancialOnlyReportPeriod(title) is None:
            continue
        registered.add(identity)
        if not checked:
            pending.add(identity)
            if published >= starts[EvidenceMarket(code)].isoformat():
                daily.add(identity)
    return _Inventory(frozenset(registered), frozenset(pending), frozenset(daily), targets, older, unchecked)


def _decisions(
    raw: SQLiteConnection, formal: SQLiteConnection, scope: CompanySyncRoundScope, extraction_hash: bytes,
    inventory: _Inventory, stopped: Callable[[], bool], *, candidate: bool,
) -> _Deferred:
    documents = ReadUnusedCompanyFinancialInputs(
        raw, formal, scope.codes, scope.cutoff, extraction_hash, cancel_requested=stopped, daily_candidate=candidate,
    )
    targets = ReadUnusedCompanyFinancialTargets(
        raw, formal, inventory.targets, scope.cutoff, extraction_hash, cancel_requested=stopped, daily_candidate=candidate,
    )
    return _Deferred(documents & inventory.registered, targets)


def _counts(inventory: _Inventory, deferred: _Deferred) -> dict[str, object]:
    return {
        "deferred_targets": len(deferred.targets),
        "deferred_registered_reports": len(deferred.documents),
        "deferred_inside_increment": len(deferred.documents & inventory.daily),
        "pending_registered_documents": inventory.unchecked - len(deferred.documents & inventory.pending),
        "decisions_sha256": CanonicalDigest(deferred),
    }


def _replay(
    raw: SQLiteConnection, formal: SQLiteConnection, journal: SQLiteConnection, extraction_hash: bytes,
    stopped: Callable[[], bool],
) -> dict[str, object]:
    EnsureSQLiteSchema(journal, COMPANY_SYNC_JOURNAL_SCHEMA, exact=True)
    EnsureSQLiteSchema(raw, COMPANY_SOURCE_SCHEMA, exact=True)
    EnsureSQLiteSchema(formal, COMPANY_FACTS_SCHEMA, exact=True)
    active = ReadCompanySyncActivePlan(journal)
    if active is None:
        raise ValueError("company_replay_scope_missing")
    round_id, scope, plans, _ = active
    if (round_id != CompanySyncRoundIdentity(scope, plans)
        or not {CompanySyncFamily.FINANCIAL, CompanySyncFamily.ANNOUNCEMENTS}.issubset(scope.families)
        or tuple(row[0] for row in raw.run("SELECT code FROM company_population ORDER BY code")) != scope.codes):
        raise ValueError("company_replay_scope_mismatch")
    parent = ReadCompanyPublicationIdentity(formal)
    current = ReadCompanyPublicationIdentity(raw)
    if (parent is None or parent.extraction_hash != extraction_hash or parent.published_at > scope.cutoff
        or current is None or current.extraction_hash != extraction_hash or current.published_at > scope.cutoff
        or not HasCompanyNormalizationReceipt(raw, formal, current, parent)):
        raise ValueError("company_replay_publication_unverified")
    plan = next(item for item in plans if item.family is CompanySyncFamily.FINANCIAL)
    query = ResolveCompanyFinancialScoringQuery(scope.cutoff, plan)
    if not isinstance(query, CompanyLatestFinancialQuery):
        raise ValueError("company_replay_latest_plan_required")
    starts: dict[Market, date] = {}
    annual_complete: dict[str, bool] = {}
    for market in sorted({EvidenceMarket(code) for code in scope.codes}):
        start = ReadCompanyLatestAnnouncementWindow(raw, scope.identity, scope.cutoff, market)
        if start is None:
            raise ValueError("company_replay_increment_missing")
        starts[market] = start
        annual_complete[market] = IsCompanyAnnouncementDirectoryComplete(
            raw, DisclosurePartition(market, query.start, query.end), scope.cutoff,
        )
    series = ReadCompanyLatestFinancialSeries(raw, query, scope.codes, scope.cutoff)
    key = CompanyLatestFinancialScope(query, scope.codes, scope.cutoff)
    batch = ReadRoundCompanyFinancialBatch(raw, key, len(scope.codes), series=series)
    observations = ReadClosedCompanyFinancialObservations(raw, query, scope.codes, scope.cutoff)
    members = frozenset(item.financial.code for item in observations)
    if (not batch.pages_complete or not series.complete or len(members) != len(observations)
        or len(observations) != batch.latest_observed_stocks or not members.issubset(scope.codes)
        or any(item.observed_at > scope.cutoff for item in observations)):
        raise ValueError("company_replay_financial_batch_unverified")
    work = CompanyFinancialDocumentWork(lambda: observations, scope.codes, scope, ())
    inventory = _inventory(raw, formal, scope, starts, work.pending_financial_targets(raw))
    baseline = _decisions(raw, formal, scope, extraction_hash, inventory, stopped, candidate=False)
    candidate = _decisions(raw, formal, scope, extraction_hash, inventory, stopped, candidate=True)
    if (not baseline.documents <= candidate.documents or not baseline.targets <= candidate.targets
        or not candidate.targets <= inventory.older_targets):
        raise ValueError("company_replay_decision_inconsistent")
    extra = _Deferred(candidate.documents - baseline.documents, candidate.targets - baseline.targets)
    contracts = tuple(tuple(row) for row in raw.run(
        "SELECT * FROM disclosure_query_contracts ORDER BY market,start_date,end_date,scope",
    ))
    return {
        "round_sha256": round_id, "cutoff": scope.cutoff.isoformat(), "publication": parent.content_hash.hex(),
        "published_at": parent.published_at.isoformat(), "stocks": len(scope.codes),
        "increment_starts": {market: day.isoformat() for market, day in starts.items()},
        "financial": {
            "observed_stocks": len(members), "missing_fields": dict(batch.missing_fields),
            "pages": batch.accepted_pages, "rows": batch.accepted_raw_rows, "skipped_rows": batch.skipped_rows,
            "page_receipts_sha256": series.watermark,
            "targets_before_retirement": len(inventory.targets), "older_targets": len(inventory.older_targets),
        },
        "annual": {
            "start": query.start.isoformat(), "end": query.end.isoformat(), "directory_complete": annual_complete,
            "page_contracts": len(contracts), "page_contracts_sha256": CanonicalDigest(contracts),
        },
        "inventory": {
            "unchecked_registered_documents": inventory.unchecked, "registered_reports": len(inventory.registered),
            "pending_registered_reports": len(inventory.pending), "pending_inside_increment": len(inventory.daily),
            "retry_records": raw.run("SELECT COUNT(*) FROM document_retries").require_one()[0],
            "dependencies": raw.run("SELECT COUNT(*) FROM company_material_dependencies").require_one()[0],
            "open_steps": journal.run("SELECT COUNT(*) FROM company_sync_step WHERE round_id=? AND complete=0",
                                      (round_id,)).require_one()[0],
        },
        "baseline": _counts(inventory, baseline), "candidate": _counts(inventory, candidate),
        "additional_deferred_targets": len(extra.targets),
        "additional_deferred_inside_increment": len(extra.documents & inventory.daily),
        "status": "passed", "scope": "frozen_financial_decisions_only",
        "network_requests": 0, "production_enabled": False, "performance_verified": False,
        "recovery_replayed": False, "annual_fill_executed": False,
        "download_bytes": None, "pdf_extractions": None, "ocr_calls": None,
    }


def ReplayCompanyDaily(
    paths: DataPaths, *, sqlite_policy: SQLiteIoPolicy, extraction_hash: bytes, expected: str | None = None,
) -> dict[str, object]:
    """Bind both evaluations to exactly one pre-checkpointed read-only copy."""
    deadline = time.monotonic() + 180

    def stopped() -> bool:
        return time.monotonic() >= deadline

    def check() -> None:
        if stopped():
            raise TimeoutError("company_replay_timeout")

    try:
        with ExitStack() as stack:
            _check_static(paths)
            for database in (paths.company_sources, paths.company_sync, paths.company):
                stack.enter_context(OpenRegularFile(database, maximum_bytes=4 * 1024**3, check=check))
            digest = _fingerprint(paths, sqlite_policy, check)
            if expected is not None and expected != digest:
                raise ValueError("company_replay_snapshot_mismatch")

            def pinned(path: Path) -> SQLiteConnection:
                db = stack.enter_context(SQLiteSession(path, _FROZEN, sqlite_policy=sqlite_policy, cancel_requested=stopped))
                stack.enter_context(SQLiteTransaction(db))
                return db

            report = _replay(pinned(paths.company_sources), pinned(paths.company), pinned(paths.company_sync), extraction_hash, stopped)
            if _fingerprint(paths, sqlite_policy, check) != digest:
                raise ValueError("company_replay_snapshot_changed")
            return {**report, "input_sha256": digest}
    except sqlite3.Error as exc:
        if stopped():
            raise TimeoutError("company_replay_timeout") from exc
        raise CompanyReplayDatabaseError("company_replay_database_unreadable") from exc


def Run(action_identity: str, arguments: list[str]) -> ToolOutcome:
    if action_identity != "company-daily-replay":
        raise ValueError("unknown_company_daily_replay_action")
    parser = argparse.ArgumentParser(description="对仓库外冻结日更三库复核财报派发判定，不下载、不发布。", allow_abbrev=False)
    parser.add_argument("--data-root", required=True, type=Path, help="含 company 子目录、三库和正式封签的已检查点副本")
    parser.add_argument("--expect-input-sha256", help="绑定上一次报告中的 input_sha256")
    args = parser.parse_args(arguments)
    runtime = LoadRuntimeSettings(PROJECT_ROOT / "config/runtime.json", offline=True)
    source = ExternalProjectionPath(args.data_root, "--data-root", (PROJECT_ROOT, runtime.data_paths.root, runtime.runtime_dir))
    strategy = LoadStrategySettings(runtime.strategy_config_path)
    return ToolOutcome(0, ReplayCompanyDaily(
        DataPaths(source), sqlite_policy=BuildSQLitePolicy(runtime),
        extraction_hash=CompanyExtractionHash(strategy.company_scoring.events), expected=args.expect_input_sha256,
    ))
