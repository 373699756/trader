"""Read-only recovery evidence for current company failure identities."""

from __future__ import annotations

import hashlib
import json
import os
import re
from collections import Counter
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import cast

from trader.download.domain.company_evidence import CompanyDocumentFailureRules
from trader.download.infra.company_facts_index import ReadCompanyPublicationIdentity
from trader.download.infra.company_journal_projection import DOCUMENT_REPLACED
from trader.download.infra.company_raw_files import CompanyRawFiles
from trader.infra.regular_file import ReadRegularFile
from trader.infra.sqlite_connection import SQLiteConnectionOptions, SQLiteSession, SQLiteTransaction
from trader.infra.sqlite_policy import SQLiteIoPolicy

_KNOWN_FAILURES = frozenset(reason for reason, _, _ in CompanyDocumentFailureRules()) | {
    "connection_failed", "transport_failed", "HttpTimeout", "HttpCancelled", "HttpResponseTooLarge",
    "cninfo_query_coverage_mismatch", "source_attempt_unconfirmed", "company_raw_capacity_unavailable",
}


@dataclass(frozen=True)
class CompanyFailureIdentity:
    source_key: str
    record_hash: str


class CompanyFailureAuditTimeoutError(TimeoutError):
    """The caller's shared audit deadline expired."""


def _safe_failure(reason: str) -> str:
    return reason if reason in _KNOWN_FAILURES or re.fullmatch(r"http_[345]\d\d", reason) else "other"


def AuditCompanyRequestHistory(
    path: Path,
    *,
    sqlite_policy: SQLiteIoPolicy,
    cancel_requested: Callable[[], bool],
) -> dict[str, object]:
    """Count physical attempts independently of material acceptance and publication."""
    failures: Counter[str] = Counter()
    step_failures: Counter[str] = Counter()
    attempts = replaced = unknown = recovered = same_step = 0
    with (
        SQLiteSession(
            path,
            SQLiteConnectionOptions(read_only=True, timeout_seconds=5),
            sqlite_policy=sqlite_policy,
            cancel_requested=cancel_requested,
        ) as connection,
        SQLiteTransaction(connection),
    ):
        for observed, failure, count, later, retried in connection.run(
            """WITH requests AS (
                SELECT observed, failure, attempt, request_hash, round_id, family, step,
                       CASE WHEN observed=1 AND status BETWEEN 200 AND 299 AND failure='' THEN attempt END AS success
                FROM company_sync_request
            ), recovery AS (
                SELECT observed, failure, attempt,
                    MAX(success) OVER (PARTITION BY request_hash) AS last_success,
                    MAX(success) OVER (PARTITION BY request_hash,round_id,family,step) AS step_success
                FROM requests
            )
            SELECT observed,failure,COUNT(*),COUNT(CASE WHEN last_success>attempt THEN 1 END),
                   COUNT(CASE WHEN step_success>attempt THEN 1 END)
            FROM recovery GROUP BY observed,failure"""
        ):
            attempts += count
            if not observed:
                if failure == DOCUMENT_REPLACED:
                    replaced += count
                else:
                    unknown += count
            elif failure:
                failures[_safe_failure(failure)] += count
                recovered += later
                same_step += retried
        for reason, count in connection.run(
            """SELECT COALESCE(NULLIF(failure,''),'company_raw_capacity_unavailable'),COUNT(*)
               FROM company_sync_step WHERE failure<>'' OR gaps LIKE '%"company_raw_capacity_unavailable"%'
               GROUP BY failure"""
        ):
            step_failures[_safe_failure(reason)] += count
    return {
        "available": True,
        "attempts": attempts,
        "failed_attempts": sum(failures.values()),
        "later_success": recovered,
        "same_step_success": same_step,
        "unobserved_replaced": replaced,
        "unconfirmed": unknown,
        "failures": dict(failures),
        "step_failures": dict(step_failures),
    }


@dataclass
class _RetainedFailures:
    available: bool = False
    counts: Counter[CompanyFailureIdentity] = field(default_factory=Counter)
    last: dict[CompanyFailureIdentity, datetime] = field(default_factory=dict)
    reasons: Counter[str] = field(default_factory=Counter)
    invalid: int = 0
    truncated: bool = False
    pdfs: int = 0

    def observe(self, path: Path) -> None:
        record = json.loads(ReadRegularFile(path, maximum_bytes=16_384))
        if not isinstance(record, dict) or record.get("source") != "cninfo":
            raise ValueError("company_failure_source_invalid")
        key, revision, policy, attempted, reason = (
            record.get(name) for name in ("source_key", "record_hash", "policy", "attempted_at", "failure")
        )
        if (
            not isinstance(key, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,240}", key)
            or not isinstance(revision, str) or not re.fullmatch(r"[a-f0-9]{64}", revision)
            or not isinstance(policy, str) or not policy or not isinstance(attempted, str)
            or not isinstance(reason, str) or not reason
        ):
            raise ValueError("company_failure_record_invalid")
        when = datetime.fromisoformat(attempted)
        directory = CompanyRawFiles.document_key("cninfo", key, revision)
        if (
            when.utcoffset() is None or path.name != CompanyRawFiles.failure_filename(policy, attempted)
            or path.parent.name != directory or path.parent.parent.name != directory[:2]
        ):
            raise ValueError("company_failure_identity_invalid")
        identity = CompanyFailureIdentity(key, revision)
        self.counts[identity] += 1
        self.last[identity] = max(self.last.get(identity, when), when)
        self.reasons[_safe_failure(reason)] += 1


def _retained_failures(root: Path, limit: int, cancel_requested: Callable[[], bool]) -> _RetainedFailures:
    result = _RetainedFailures()
    failed = root / "failed"
    if root.is_symlink() or failed.is_symlink():
        result.invalid += 1
        return result
    if not failed.is_dir():
        return result
    result.available = True
    stack = [(failed, 0)]
    scanned = 0
    while stack:
        directory, depth = stack.pop()
        with os.scandir(directory) as entries:
            for entry in entries:
                if cancel_requested():
                    raise CompanyFailureAuditTimeoutError("company_database_audit_budget_exhausted")
                if entry.is_symlink():
                    result.invalid += 1
                elif entry.is_dir(follow_symlinks=False):
                    if depth < 2 and len(stack) < limit + 256:
                        stack.append((Path(entry.path), depth + 1))
                    elif depth < 2:
                        result.truncated = True
                elif entry.name.endswith(".pdf") and entry.is_file(follow_symlinks=False):
                    result.pdfs += 1
                elif entry.name.startswith("failure-") and entry.name.endswith(".json"):
                    if scanned >= limit:
                        result.truncated = True
                        continue
                    scanned += 1
                    try:
                        result.observe(Path(entry.path))
                    except (OSError, ValueError, RecursionError):
                        result.invalid += 1
    return result


def ParseCompanyFailureIdentity(diagnostic: str) -> CompanyFailureIdentity | None:
    values: dict[str, str] = {}
    for part in diagnostic.split(" > "):
        key, separator, value = part.partition("=")
        if key not in {"object_id", "revision"}:
            continue
        if not separator or key in values or re.fullmatch(r"[A-Za-z0-9_-]{1,240}", value) is None:
            return None
        values[key] = value
    if set(values) != {"object_id", "revision"}:
        return None
    return CompanyFailureIdentity(values["object_id"], values["revision"])


def AuditCompanyFailureObjects(
    path: Path,
    facts_path: Path | None,
    events: Sequence[Mapping[str, object]],
    *,
    file_limit: int,
    sqlite_policy: SQLiteIoPolicy,
    cancel_requested: Callable[[], bool],
) -> dict[str, object]:
    """Union revisions across inventories, keeping their event counts separate."""
    files = _retained_failures(path.parent / "raw", file_limit, cancel_requested)
    result: dict[str, object] = {
        "available": False, "receipts": [], "file_inventory_available": files.available,
        "file_events": sum(files.counts.values()) if files.available else None,
        "file_failures": dict(files.reasons) if files.available else None,
        "file_objects": len(files.counts) if files.available else None,
        "invalid_files": files.invalid, "files_truncated": files.truncated,
        "retained_failed_pdfs": files.pdfs if files.available else None,
    }
    if facts_path is None:
        return result
    grouped: Counter[CompanyFailureIdentity] = Counter()
    unidentified = 0
    for event in events:
        if cancel_requested():
            raise CompanyFailureAuditTimeoutError("company_database_audit_budget_exhausted")
        diagnostic = event.get("diagnostic")
        identity = ParseCompanyFailureIdentity(diagnostic) if isinstance(diagnostic, str) else None
        if event.get("supplier") != "cninfo" or identity is None:
            unidentified += 1
        else:
            grouped[identity] += 1
    objects: list[dict[str, object]] = []
    receipts: list[dict[str, object]] = []
    options = SQLiteConnectionOptions(read_only=True, timeout_seconds=5)
    with (
        SQLiteSession(path, options, sqlite_policy=sqlite_policy, cancel_requested=cancel_requested) as raw,
        SQLiteSession(facts_path, options, sqlite_policy=sqlite_policy, cancel_requested=cancel_requested) as formal,
    ):
        versions = (raw.run("PRAGMA data_version").require_one()[0], formal.run("PRAGMA data_version").require_one()[0])
        with SQLiteTransaction(raw), SQLiteTransaction(formal):
            publication = ReadCompanyPublicationIdentity(formal)
            population = tuple(row[0] for row in raw.run("SELECT code FROM company_population ORDER BY code"))
            population_hash = hashlib.sha256("\n".join(population).encode()).hexdigest()
            identities = grouped.keys() | files.counts.keys()
            for identity in sorted(identities, key=lambda item: (item.source_key, item.record_hash)):
                if cancel_requested():
                    raise CompanyFailureAuditTimeoutError("company_database_audit_budget_exhausted")
                row = raw.run(
                    "SELECT d.id,d.record_hash,d.body_hash,d.body_checked,e.extracted_at FROM disclosures d "
                    "LEFT JOIN document_extractions e ON e.disclosure_id=d.id AND e.record_hash=d.record_hash "
                    "WHERE d.source='cninfo' AND d.source_key=?",
                    (identity.source_key,),
                ).fetchone()
                state = "source_missing"
                last_failure = files.last.get(identity)
                recovery_seconds = None
                if row is not None and row[1] != identity.record_hash:
                    state = "revision_changed"
                elif row is not None:
                    if row[3] and row[2] is not None and row[4] is not None and last_failure is not None:
                        extracted = datetime.fromisoformat(row[4])
                        if (
                            extracted.utcoffset() is not None and extracted >= last_failure
                            and not files.truncated and not files.invalid
                        ):
                            recovery_seconds = (extracted - last_failure).total_seconds()
                    codes = tuple(code[0] for code in raw.run(
                        "SELECT c.code FROM disclosure_codes c JOIN company_population p ON p.code=c.code "
                        "WHERE c.disclosure_id=? ORDER BY c.code", (row[0],),
                    ))
                    state = "outside_population" if not codes else "pending_processing" if not row[3] or row[2] is None else "pending_publication"
                    matched = 0
                    directories = 0
                    if codes and publication is not None and row[3] and row[2] is not None:
                        for code in codes:
                            receipt = formal.run(
                                "SELECT source,source_key,code,record_hash,outcome,policy_id,published_at FROM company_input_receipt "
                                "WHERE source='cninfo' AND source_key=? AND code=? AND record_hash=? AND extraction_hash=? "
                                "AND body_hash IS ? AND outcome IN ('valid','directory_observed')",
                                (identity.source_key, code, identity.record_hash, publication.extraction_hash, row[2]),
                            ).fetchone()
                            if receipt is not None and receipt["outcome"] == "directory_observed":
                                directories += 1
                            elif receipt is not None:
                                receipts.append(dict(zip(
                                    ("source", "source_key", "code", "record_hash", "outcome", "policy", "published_at"),
                                    tuple(receipt), strict=True,
                                )))
                                matched += 1
                        if matched == len(codes):
                            state = "published"
                        elif directories == len(codes):
                            state = "directory_observed"
                objects.append({
                    "source_key": identity.source_key, "record_hash": identity.record_hash,
                    "events": grouped[identity], "file_events": files.counts[identity] if files.available else None,
                    "state": state,
                    "last_failure_at": last_failure.isoformat() if last_failure else None,
                    "recovery_seconds": recovery_seconds,
                })
        stable = versions == (raw.run("PRAGMA data_version").require_one()[0], formal.run("PRAGMA data_version").require_one()[0])
    confirmed = stable and files.available and not files.truncated and not files.invalid
    recovered = sum(item["recovery_seconds"] is not None for item in objects)
    pending = sum(item["state"] == "pending_processing" and bool(item["file_events"]) for item in objects)
    result.update({
        "available": True, "stable_read": stable, "events": len(events), "unidentified_events": unidentified,
        "recovered_bodies": recovered if confirmed else None,
        "pending_bodies": pending if confirmed else None,
        "unconfirmed_bodies": len(files.counts) - recovered - pending if confirmed else None,
        "population_stocks": len(population), "population_hash": population_hash,
        "publication_hash": publication.content_hash.hex() if publication is not None else None,
        "extraction_hash": publication.extraction_hash.hex() if publication is not None else None,
        "object_count": len(objects), "states": dict(Counter(str(item["state"]) for item in objects)),
        "objects": objects, "receipts": receipts,
    })
    if not stable:
        InvalidateCompanyFailureObjects(result)
    return result


def InvalidateCompanyFailureObjects(result: dict[str, object]) -> None:
    """Withdraw recovery and publication conclusions when a read window changes."""
    result["stable_read"] = False
    objects = cast(list[dict[str, object]], result["objects"])
    for item in objects:
        item["state"] = "unconfirmed"
        item["recovery_seconds"] = None
    result["states"] = {"unconfirmed": len(objects)} if objects else {}
    result["receipts"] = []
    result["recovered_bodies"] = result["pending_bodies"] = result["unconfirmed_bodies"] = None
