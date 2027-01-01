"""Durable fixed-round scope, physical request allowance and step acknowledgements."""

import base64
import hashlib
import json
from collections.abc import Callable, Iterator
from contextlib import contextmanager, nullcontext
from dataclasses import replace
from datetime import datetime
from pathlib import Path
from threading import get_ident
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo

from trader.download.application.company_failures import CNINFO_DOCUMENT_REJECTION_LIMIT
from trader.download.application.company_round_progress import CompanyRequestProgress
from trader.download.application.company_sync import (
    CompanyDirectoryResponseReceipt,
    CompanyDocumentRequestIntent,
    CompanyDocumentTransfer,
)
from trader.download.domain.company_evidence import CompanyDatabaseIncompatibleError, CompanyDatabaseRole, Disclosure
from trader.download.domain.company_sync import (
    CompanySourceBudgetError,
    CompanySyncFamily,
    CompanySyncFamilyResult,
    CompanySyncPhasePlan,
    CompanySyncPhaseState,
    CompanySyncRequestHash,
    CompanySyncResume,
    CompanySyncRoundIdentity,
    CompanySyncRoundScope,
    CompanySyncStepResult,
    UnconfirmedDirectoryRequestError,
)
from trader.download.infra.company_disclosure_source import (
    CNINFO_DIRECTORY_URL,
    CNINFO_DOCUMENT_PREFIX,
    CompanyDownloadCapacityError,
)
from trader.download.infra.company_document_transfer import (
    CompanyDocumentVerificationRetryFailure,
    ReadCompanyDocumentRequest,
    RetainCompanyDocumentTransfer,
)
from trader.download.infra.company_journal_projection import (
    DIRECTORY_RECOVERY_GAP_PREFIX,
    DOCUMENT_RECOVERY_GAP_PREFIX,
    DOCUMENT_REPLACED,
    DOCUMENT_RETRY_AT_PREFIX,
    DOCUMENT_VERIFICATION_ORIGIN_PREFIX,
    CanRetryJournalRejection,
    CompanyJournalProjection,
    JournalStrings,
)
from trader.download.infra.company_structured_source import EastmoneyCompanySource
from trader.download.infra.company_sync_io import CompanySyncIoBudget
from trader.infra.atomic_files import AtomicWriteJson
from trader.infra.http_contracts import HttpAttempt, HttpRequest, HttpResponse
from trader.infra.regular_file import OpenRegularFile
from trader.infra.serialization.canonical_codec import CanonicalDigest
from trader.infra.sqlite_connection import (
    EnsureSQLiteSchema,
    SQLiteConnection,
    SQLiteConnectionOptions,
    SQLiteSchema,
    SQLiteSession,
    SQLiteTransaction,
)
from trader.infra.sqlite_policy import SQLiteIoPolicy

_DIRECTORY_HOST = urlsplit(CNINFO_DIRECTORY_URL).hostname
_DOCUMENT_HOST = urlsplit(CNINFO_DOCUMENT_PREFIX).hostname
_DIRECTORY_RESPONSE_LIMIT = 16 * 1024 * 1024
# The journal uses a NOT NULL integer. Zero reserves a deliberately offline
# run, so use a distinct value for a run with no request ceiling.
_UNLIMITED_REQUESTS = -1
_REJECTED_RATIO_PAGES = frozenset({"company_ratio_source_page_mismatch", "company_ratio_source_key_order_invalid"})


COMPANY_SYNC_JOURNAL_SCHEMA = SQLiteSchema((
    """CREATE TABLE company_sync_round (
      round_id TEXT PRIMARY KEY,cutoff TEXT NOT NULL,max_source_calls INTEGER NOT NULL,
      active INTEGER NOT NULL CHECK(active IN (0,1))
    ) WITHOUT ROWID""",
    "CREATE UNIQUE INDEX company_sync_one_active ON company_sync_round(active) WHERE active=1",
    """CREATE TABLE company_sync_code (
      round_id TEXT NOT NULL,code TEXT NOT NULL,PRIMARY KEY(round_id,code)
    ) WITHOUT ROWID""",
    """CREATE TABLE company_sync_plan (
      round_id TEXT NOT NULL,family TEXT NOT NULL,position INTEGER NOT NULL,request_hash TEXT NOT NULL,
      gaps TEXT NOT NULL,refresh_on_input_change INTEGER NOT NULL,PRIMARY KEY(round_id,family)
    ) WITHOUT ROWID""",
    """CREATE TABLE company_sync_local_plan (
      round_id TEXT NOT NULL,family TEXT NOT NULL,request_hash TEXT NOT NULL,gaps TEXT NOT NULL,
      PRIMARY KEY(round_id,family,request_hash)
    ) WITHOUT ROWID""",
    """CREATE TABLE company_sync_step (
      round_id TEXT NOT NULL,family TEXT NOT NULL,step INTEGER NOT NULL,state_hash TEXT NOT NULL,
      source_required INTEGER NOT NULL,complete INTEGER NOT NULL DEFAULT 0,
      processed INTEGER,can_continue INTEGER,accepted INTEGER,changed_codes TEXT,gaps TEXT,
      pending INTEGER,failure TEXT,deferred INTEGER NOT NULL DEFAULT 0,PRIMARY KEY(round_id,family,step)
    ) WITHOUT ROWID""",
    """CREATE TABLE company_sync_request (
      attempt INTEGER PRIMARY KEY,round_id TEXT NOT NULL,family TEXT NOT NULL,step INTEGER NOT NULL,
      request_hash TEXT NOT NULL,host TEXT NOT NULL,method TEXT NOT NULL,
      observed INTEGER NOT NULL DEFAULT 0,status INTEGER,failure TEXT NOT NULL DEFAULT ''
    )""",
))


def ReadCompanySyncActivePlan(
    connection: SQLiteConnection,
) -> tuple[str, CompanySyncRoundScope, tuple[CompanySyncPhasePlan, ...], int | None] | None:
    """Decode the active frozen population and plans in the caller's existing read transaction."""
    row = connection.run("SELECT round_id,cutoff,max_source_calls FROM company_sync_round WHERE active=1").fetchone()
    if row is None:
        return None
    codes = tuple(item[0] for item in connection.run("SELECT code FROM company_sync_code WHERE round_id=? ORDER BY code", (row[0],)))
    plans = tuple(CompanySyncPhasePlan(_phase_family(item[0]), item[1], JournalStrings(item[2]), bool(item[3])) for item in connection.run(
        "SELECT family,request_hash,gaps,refresh_on_input_change FROM company_sync_plan WHERE round_id=? ORDER BY position", (row[0],),
    ))
    limit = None if row[2] == _UNLIMITED_REQUESTS else row[2]
    return row[0], CompanySyncRoundScope(codes, datetime.fromisoformat(row[1]), tuple(plan.family for plan in plans)), plans, limit


class SQLiteCompanySyncRoundJournal:
    """One scope survives process restart; observer output never refunds requests.

    A request row is committed before the transport is allowed to perform I/O.
    Its request digest binds the real URL/body without persisting those values.
    The after-attempt observer supplies diagnostics only. An unobserved or
    unacknowledged attempt remains consumed and cannot authorize its own retry.
    """

    def __init__(
        self,
        path: Path,
        *,
        sqlite_policy: SQLiteIoPolicy,
        publication_identity: Callable[[], str],
        io_budget: CompanySyncIoBudget | None = None,
        observe_requests: Callable[[CompanyRequestProgress], None] | None = None,
        observe_request_failure: Callable[[tuple[str, CompanySyncFamily, int], int, HttpAttempt], None] | None = None,
    ) -> None:
        self.path = path
        self._io_budget = io_budget
        self._sqlite_policy = sqlite_policy
        self._publication_identity = publication_identity
        self._observe_requests = observe_requests
        self._observe_request_failure = observe_request_failure
        self._latest_request_progress: CompanyRequestProgress | None = None
        self._executing: tuple[str, CompanySyncFamily, int] | None = None
        self._verification: tuple[CompanyDocumentRequestIntent, Callable[[], datetime]] | None = None
        self._writer: SQLiteConnection | None = None
        self._writer_thread: int | None = None
        self._writer_identity: tuple[int, int] | None = None
        self._projection: CompanyJournalProjection | None = None

    @property
    def executing_step(self) -> tuple[str, CompanySyncFamily, int] | None:
        """Identify a newly started durable intent while it executes."""
        return self._executing

    def _report_requests(self, progress: CompanyRequestProgress | None) -> None:
        if progress is not None and self._observe_requests is not None and progress != self._latest_request_progress:
            self._latest_request_progress = progress
            self._observe_requests(progress)

    @contextmanager
    def writer_session(self) -> Iterator[None]:
        """Share the sole writer's handle for one locked run. Other threads use their own snapshots."""
        if self._writer is not None:
            raise ValueError("company_sync_journal_writer_already_open")
        if self._io_budget is not None and self._io_budget.deadline is not None:
            # Time-limited diagnostics retain a fresh, shrinking SQL busy timeout per operation.
            yield
            return
        stopped = self._io_budget.stopped if self._io_budget is not None else None
        stamp = self.path.stat()
        with SQLiteSession(self.path, SQLiteConnectionOptions(journal_mode="WAL"),
                           sqlite_policy=self._sqlite_policy, cancel_requested=stopped) as connection:
            opened = self.path.stat()
            if (opened.st_dev, opened.st_ino) != (stamp.st_dev, stamp.st_ino):
                raise ValueError("company_sync_journal_replaced_during_run")
            self._writer, self._writer_thread = connection, get_ident()
            self._writer_identity = (stamp.st_dev, stamp.st_ino)
            self._projection = CompanyJournalProjection(connection)
            try:
                yield
            finally:
                self._projection = self._writer = self._writer_thread = self._writer_identity = None

    @contextmanager
    def _session(self, path: Path, options: SQLiteConnectionOptions | None = None, *,
        sqlite_policy: SQLiteIoPolicy, cancel_requested: Callable[[], bool] | None = None) -> Iterator[SQLiteConnection]:
        actual_options = SQLiteConnectionOptions() if options is None else options
        if self._writer is not None and self._writer_thread == get_ident() and cancel_requested is None:
            stamp = path.stat()
            if (stamp.st_dev, stamp.st_ino) != self._writer_identity:
                raise ValueError("company_sync_journal_replaced_during_run")
            with self._io_budget.access() if self._io_budget is not None else nullcontext():
                yield self._writer
        elif self._io_budget is not None:
            with self._io_budget.session(path, actual_options, sqlite_policy=sqlite_policy, cancel_requested=cancel_requested) as connection:
                yield connection
        else:
            with SQLiteSession(path, actual_options, sqlite_policy=sqlite_policy, cancel_requested=cancel_requested) as connection:
                yield connection

    def initialize(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self._session(self.path, sqlite_policy=self._sqlite_policy) as connection:
            EnsureSQLiteSchema(connection, COMPANY_SYNC_JOURNAL_SCHEMA, allow_create=True, exact=True)

    def _write_transaction(self, connection: SQLiteConnection) -> SQLiteTransaction:
        # A diagnostic's one-operation native wait already consumes its shrinking
        # time budget. Only ordinary cancellable writes may wait for a reader again.
        check = self._io_budget.check if self._io_budget is not None and self._io_budget.deadline is None else None
        return SQLiteTransaction(connection, immediate=True, check_commit_retry=check)

    def validate_existing(self) -> None:
        if self.path.exists():
            # The sync owner must let SQLite roll back an interrupted transaction before reading the ledger.
            with self._session(self.path, SQLiteConnectionOptions(query_only=True), sqlite_policy=self._sqlite_policy) as connection:
                EnsureSQLiteSchema(connection, COMPANY_SYNC_JOURNAL_SCHEMA, validate=_validate_unfinished_families, exact=True)

    def unfinished_round(self) -> CompanySyncResume | None:
        with self._session(self.path, SQLiteConnectionOptions(read_only=True), sqlite_policy=self._sqlite_policy) as connection, SQLiteTransaction(connection):
            plan = ReadCompanySyncActivePlan(connection)
            if plan is None:
                return None
            return CompanySyncResume(*plan, self._request_counts(connection, plan[0])[0])

    def begin(self, scope: CompanySyncRoundScope, plans: tuple[CompanySyncPhasePlan, ...], *, max_source_calls: int | None,
        after_backfill: str | None = None, latest_only: bool = False,
        open_ratios: tuple[CompanySyncPhaseState, ...] = ()) -> str:
        if max_source_calls is not None and (type(max_source_calls) is not int or not 0 <= max_source_calls <= 2048):
            raise ValueError("company_sync_source_budget_invalid")
        round_id = CompanySyncRoundIdentity(scope, plans)
        with (
            self._session(self.path, sqlite_policy=self._sqlite_policy) as connection,
            self._write_transaction(connection) as transaction,
        ):
            limit = _UNLIMITED_REQUESTS if max_source_calls is None else max_source_calls
            if after_backfill is not None:
                if not _only_backfill(connection, after_backfill, scope.cutoff, allow_local_step=False,
                                      latest_only=latest_only, open_ratios=open_ratios):
                    raise ValueError("company_sync_backfill_handoff_changed")
                connection.run("UPDATE company_sync_round SET active=0 WHERE round_id=? AND active=1", (after_backfill,))
            self._begin(connection, round_id, scope, plans, limit)
            progress = self._request_progress(connection, round_id)
            transaction.commit()
            self._report_requests(progress)
        return round_id

    @staticmethod
    def _begin(
        connection: SQLiteConnection,
        round_id: str,
        scope: CompanySyncRoundScope,
        plans: tuple[CompanySyncPhasePlan, ...],
        limit: int,
    ) -> None:
        current = connection.run("SELECT round_id,max_source_calls FROM company_sync_round WHERE active=1").fetchone()
        if current is not None:
            if current[0] != round_id or (current[1] != limit and limit != _UNLIMITED_REQUESTS):
                raise ValueError("company_sync_active_scope_must_resume")
            if current[1] != limit:
                connection.run("UPDATE company_sync_round SET max_source_calls=? WHERE round_id=?", (limit, round_id))
            # The HTTP observation may have committed just before a crash in the producer.
            # Only this exact local refusal proves that a successful GET was not accepted.
            blocked = connection.run("""
                SELECT p.gaps FROM company_sync_step s JOIN company_sync_plan p USING(round_id,family)
                JOIN company_sync_request r USING(round_id,family,step)
                WHERE s.round_id=? AND s.family='announcements' AND s.complete=0 AND s.source_required=1
                  AND r.method='GET' AND r.host='static.cninfo.com.cn' AND r.status IN (200,206)
                  AND r.observed=1 AND r.failure=?
                  AND r.attempt=(SELECT MAX(attempt) FROM company_sync_request WHERE round_id=?)
                """, (round_id, CompanyDownloadCapacityError.__name__, round_id)).fetchone()
            if blocked is not None and not _has_pending_request(connection, round_id):
                SQLiteCompanySyncRoundJournal._finish(connection, round_id, "announcements", CompanySyncStepResult(
                    False, False, gaps=(*JournalStrings(blocked[0]), "company_raw_capacity_unavailable"),
                ))
            for plan in plans:
                if plan.refresh_on_input_change:
                    connection.run("INSERT OR IGNORE INTO company_sync_local_plan VALUES(?,?,?,?)",
                        (round_id, plan.family.value, plan.request_hash, json.dumps(plan.qualification_gaps)))
                    connection.run("UPDATE company_sync_plan SET request_hash=?,gaps=? WHERE round_id=? AND family=? AND refresh_on_input_change=1",
                        (plan.request_hash, json.dumps(plan.qualification_gaps), round_id, plan.family.value))
            return
        old = connection.run("SELECT 1 FROM company_sync_round WHERE round_id=?", (round_id,)).fetchone()
        if old is not None:
            raise ValueError("company_sync_closed_scope_cannot_restart")
        connection.run("INSERT INTO company_sync_round VALUES(?,?,?,1)", (round_id, scope.cutoff.isoformat(), limit))
        connection.run_many("INSERT INTO company_sync_code VALUES(?,?)", ((round_id, code) for code in scope.codes))
        connection.run_many("INSERT INTO company_sync_plan VALUES(?,?,?,?,?,?)", (
            (round_id, plan.family.value, position, plan.request_hash, json.dumps(plan.qualification_gaps), int(plan.refresh_on_input_change)) for position, plan in enumerate(plans)
        ))
        connection.run_many("INSERT INTO company_sync_local_plan VALUES(?,?,?,?)", (
            (round_id, plan.family.value, plan.request_hash, json.dumps(plan.qualification_gaps)) for plan in plans if plan.refresh_on_input_change
        ))

    def finish_refresh(self, round_id: str, *, source_removed: bool = False) -> None:
        """Explicitly release a terminated round; unknown requests require reconciliation."""
        with self._session(self.path, sqlite_policy=self._sqlite_policy) as connection, self._write_transaction(connection):
            if not self._steps_finished(connection, round_id, source_removed=source_removed):
                raise ValueError("company_sync_refresh_requires_terminal_scope")
            if _has_pending_request(connection, round_id):
                raise ValueError("company_sync_refresh_has_unknown_request")
            connection.run("UPDATE company_sync_round SET active=0 WHERE round_id=? AND active=1", (round_id,))

    def can_handoff_backfill(self, round_id: str, next_cutoff: datetime, *, latest_only: bool = False,
                             open_ratios: tuple[CompanySyncPhaseState, ...] = ()) -> bool:
        with self._session(self.path, SQLiteConnectionOptions(read_only=True), sqlite_policy=self._sqlite_policy) as connection, SQLiteTransaction(connection):
            return _only_backfill(connection, round_id, next_cutoff, allow_local_step=True,
                                  latest_only=latest_only, open_ratios=open_ratios)

    @staticmethod
    def _steps_finished(connection: SQLiteConnection, round_id: str, *, source_removed: bool) -> bool:
        if source_removed and connection.run("SELECT 1 FROM company_sync_step WHERE round_id=? AND complete=0 LIMIT 1", (round_id,)).fetchone():
            return False
        for (family,) in connection.run("SELECT family FROM company_sync_plan WHERE round_id=?", (round_id,)):
            step = connection.run("SELECT complete,can_continue,failure,processed,gaps FROM company_sync_step "
                "WHERE round_id=? AND family=? ORDER BY step DESC LIMIT 1", (round_id, family)).fetchone()
            if step is None or not step[0] or step[1] or step[2] == "source_attempt_unconfirmed":
                return False
            gaps = JournalStrings(step[4])
            if (step[2] in _REJECTED_RATIO_PAGES or "document_verification_failed" in gaps or "ratio_page_retry_exhausted" in gaps
                or not source_removed and CanRetryJournalRejection(step[3], step[2], gaps)):
                return False
        return True

    def can_refresh(self, round_id: str, *, source_removed: bool = False) -> bool:
        with self._session(self.path, SQLiteConnectionOptions(read_only=True), sqlite_policy=self._sqlite_policy) as connection, SQLiteTransaction(connection):
            if not self._steps_finished(connection, round_id, source_removed=source_removed):
                return False
            return not _has_pending_request(connection, round_id)

    def defer_unconfirmed_directory(self, round_id: str, next_cutoff: datetime) -> bool:
        """Leave an unrecoverable directory attempt charged to its terminal round."""
        if next_cutoff.utcoffset() is None:
            raise ValueError("company_round_cutoff_timezone_required")
        if self.directory_response(round_id) is not None:
            return False
        zone = ZoneInfo("Asia/Shanghai")
        with self._session(self.path, sqlite_policy=self._sqlite_policy) as connection, self._write_transaction(connection):
            row = connection.run("SELECT cutoff FROM company_sync_round WHERE round_id=? AND active=1", (round_id,)).fetchone()
            if row is None or datetime.fromisoformat(row[0]).astimezone(zone).date() >= next_cutoff.astimezone(zone).date():
                return False
            resume_needed = connection.run("""
                SELECT 1 FROM company_sync_plan p LEFT JOIN company_sync_step s
                ON s.round_id=p.round_id AND s.family=p.family AND s.step=(
                    SELECT MAX(last.step) FROM company_sync_step last WHERE last.round_id=p.round_id AND last.family=p.family
                ) WHERE p.round_id=? AND (s.step IS NULL OR s.complete=0 OR s.can_continue=1
                    OR (p.family IN ('pledge','unlock') AND (s.processed IS NOT 1 OR s.failure IS NOT NULL))) LIMIT 1
                """, (round_id,)).fetchone()
            if resume_needed is not None or connection.run("SELECT 1 FROM company_sync_step WHERE round_id=? AND complete=0 LIMIT 1",
                (round_id,)).fetchone() is not None:
                return False
            requests = tuple(connection.run("""
                SELECT r.family,r.host,r.method,r.failure,s.complete,s.can_continue,s.source_required,s.failure,s.step=(
                    SELECT MAX(last.step) FROM company_sync_step last WHERE last.round_id=r.round_id AND last.family=r.family
                ) FROM company_sync_request r JOIN company_sync_step s USING(round_id,family,step)
                WHERE r.round_id=? AND r.observed=0 AND r.failure!=? ORDER BY r.attempt LIMIT 2
                """, (round_id, DOCUMENT_REPLACED)))
            if len(requests) != 1 or tuple(requests[0]) != (
                CompanySyncFamily.ANNOUNCEMENTS.value, _DIRECTORY_HOST, "POST", "", 1, 0, 1, "source_attempt_unconfirmed", 1,
            ):
                return False
            connection.run("UPDATE company_sync_round SET active=0 WHERE round_id=? AND active=1", (round_id,))
        return True

    def recent_document_rejections(self) -> tuple[str, ...]:
        """Return the uninterrupted run of observed HTTP 555 PDF requests, newest first."""
        rejected: list[str] = []
        with self._session(self.path, SQLiteConnectionOptions(read_only=True), sqlite_policy=self._sqlite_policy) as connection:
            for row in connection.run(
                """SELECT request_hash,observed,status FROM company_sync_request
                   WHERE host=? AND method='GET' ORDER BY attempt DESC LIMIT ?""",
                (_DOCUMENT_HOST, CNINFO_DOCUMENT_REJECTION_LIMIT),
            ):
                if not row[1] or row[2] != 555:
                    break
                rejected.append(row[0])
        return tuple(rejected)

    def _request_counts(self, connection: SQLiteConnection, round_id: str) -> tuple[int, int]:
        if connection is self._writer and self._projection is not None:
            return self._projection.request_counts(round_id)
        used, unknown = connection.run("""SELECT COUNT(*),COUNT(CASE WHEN observed=0 AND failure!=? THEN 1 END)
            FROM company_sync_request WHERE round_id=?""", (DOCUMENT_REPLACED, round_id)).require_one()
        return used, unknown

    def source_calls(self, round_id: str) -> int:
        with self._session(self.path, SQLiteConnectionOptions(read_only=True), sqlite_policy=self._sqlite_policy) as connection, SQLiteTransaction(connection):
            return self._request_counts(connection, round_id)[0]

    def family(self, round_id: str, family: CompanySyncFamily) -> CompanySyncFamilyResult | None:
        with self._session(self.path, SQLiteConnectionOptions(read_only=True), sqlite_policy=self._sqlite_policy) as connection, SQLiteTransaction(connection):
            projection = self._projection if connection is self._writer else None
            return (projection or CompanyJournalProjection(connection)).family(round_id, family)

    def outstanding(self, round_id: str, family: CompanySyncFamily) -> CompanySyncPhaseState | None:
        with self._session(self.path, SQLiteConnectionOptions(read_only=True), sqlite_policy=self._sqlite_policy) as connection:
            row = connection.run("SELECT state_hash,source_required FROM company_sync_step WHERE round_id=? AND family=? AND complete=0", (round_id, family.value)).fetchone()
            return None if row is None else CompanySyncPhaseState(row[0], bool(row[1]))

    def completed_state(self, round_id: str, family: CompanySyncFamily) -> CompanySyncPhaseState | None:
        with self._session(self.path, SQLiteConnectionOptions(read_only=True), sqlite_policy=self._sqlite_policy) as connection:
            row = connection.run("SELECT state_hash,source_required FROM company_sync_step WHERE round_id=? AND family=? AND complete=1 ORDER BY step DESC LIMIT 1", (round_id, family.value)).fetchone()
            return None if row is None else CompanySyncPhaseState(row[0], bool(row[1]))

    def can_retry_ratio_page(self, round_id: str, family: CompanySyncFamily, state: CompanySyncPhaseState) -> bool:
        """A still-open, unchanged page and one observed GET permit a single new, charged attempt."""
        url = _next_ratio_url(family.value, state)
        if url is None:
            return False
        with self._session(self.path, SQLiteConnectionOptions(read_only=True), sqlite_policy=self._sqlite_policy) as connection:
            return connection.run("""
                SELECT 1 FROM company_sync_step s JOIN company_sync_round active USING(round_id)
                JOIN company_sync_request r USING(round_id,family,step)
                WHERE active.active=1 AND s.round_id=? AND s.family=? AND s.state_hash=?
                  AND s.complete=1 AND s.source_required=1 AND s.processed=0 AND s.can_continue=0
                  AND s.accepted=0 AND s.failure='source_attempt_unconfirmed'
                  AND r.request_hash=? AND r.method='GET' AND r.host=? AND r.observed=1 AND r.status=200 AND r.failure=''
                  AND NOT EXISTS(SELECT 1 FROM company_sync_step later
                      WHERE later.round_id=s.round_id AND later.family=s.family AND later.step>s.step
                        AND (later.state_hash!=s.state_hash OR later.complete=0 OR later.deferred=0
                            OR later.failure IS NOT NULL OR later.source_required=0))
                  AND NOT EXISTS(SELECT 1 FROM company_sync_request other JOIN company_sync_step t USING(round_id,family,step)
                      WHERE other.round_id=s.round_id AND other.family=s.family AND other.attempt!=r.attempt
                        AND (t.state_hash=s.state_hash OR other.request_hash=r.request_hash OR other.observed=0))
                """, (round_id, family.value, state.identity, CompanySyncRequestHash("GET", url), urlsplit(url).hostname)).fetchone() is not None

    def outstanding_family(self, round_id: str) -> CompanySyncFamily | None:
        with self._session(self.path, SQLiteConnectionOptions(read_only=True), sqlite_policy=self._sqlite_policy) as connection:
            rows = connection.run("SELECT family FROM company_sync_step WHERE round_id=? AND complete=0", (round_id,)).fetchall()
            if len(rows) > 1:
                raise ValueError("company_sync_multiple_unacknowledged_steps")
            return _phase_family(rows[0][0]) if rows else None

    def start(self, round_id: str, family: CompanySyncFamily, state: CompanySyncPhaseState) -> None:
        with self._session(self.path, sqlite_policy=self._sqlite_policy) as connection, self._write_transaction(connection):
            if connection.run("SELECT 1 FROM company_sync_step WHERE round_id=? AND complete=0", (round_id,)).fetchone() is not None:
                raise ValueError("company_sync_unacknowledged_step")
            step = connection.run("SELECT COALESCE(MAX(step),0)+1 FROM company_sync_step WHERE round_id=? AND family=?", (round_id, family.value)).require_one()[0]
            connection.run("INSERT INTO company_sync_step(round_id,family,step,state_hash,source_required) VALUES(?,?,?,?,?)", (round_id, family.value, step, state.identity, int(state.source_required)))
        self._executing = (round_id, family, step)

    def outstanding_calls(self, round_id: str, family: CompanySyncFamily) -> int:
        with self._session(self.path, SQLiteConnectionOptions(read_only=True), sqlite_policy=self._sqlite_policy) as connection:
            value: object = connection.run("SELECT COUNT(*) FROM company_sync_request r JOIN company_sync_step s ON s.round_id=r.round_id AND s.family=r.family AND s.step=r.step WHERE s.round_id=? AND s.family=? AND s.complete=0", (round_id, family.value)).require_one()[0]
            if type(value) is not int:
                raise ValueError("company_sync_journal_request_count_invalid")
            return value

    def outstanding_has_unobserved_request(self, round_id: str, family: CompanySyncFamily) -> bool:
        with self._session(self.path, SQLiteConnectionOptions(read_only=True), sqlite_policy=self._sqlite_policy) as connection:
            return connection.run("""SELECT 1 FROM company_sync_request r
                JOIN company_sync_step s ON s.round_id=r.round_id AND s.family=r.family AND s.step=r.step
                WHERE s.round_id=? AND s.family=? AND s.complete=0 AND r.observed=0 LIMIT 1""",
                (round_id, family.value)).fetchone() is not None

    def finish(self, round_id: str, family: CompanySyncFamily, result: CompanySyncStepResult) -> None:
        with self._session(self.path, sqlite_policy=self._sqlite_policy) as connection, self._write_transaction(connection):
            self._finish(connection, round_id, family.value, result)
        self._executing = None

    @staticmethod
    def _finish(connection: SQLiteConnection, round_id: str, family: str, result: CompanySyncStepResult) -> None:
        if family == "announcements" and result.failure == "source_attempt_unconfirmed":
            previous = connection.run("SELECT gaps FROM company_sync_step WHERE round_id=? AND family=? AND complete=0",
                                      (round_id, family)).require_one()[0]
            result = replace(result, gaps=(*result.gaps, *(gap for gap in JournalStrings(previous or "[]")
                if gap.startswith(DOCUMENT_VERIFICATION_ORIGIN_PREFIX))))
        changed = connection.run("""UPDATE company_sync_step SET complete=1,processed=?,can_continue=?,accepted=?,changed_codes=?,gaps=?,pending=?,failure=?,deferred=?
            WHERE round_id=? AND family=? AND complete=0""", (int(result.processed_scope_complete), int(result.can_continue), result.accepted_inputs,
            json.dumps(result.changed_codes), json.dumps(result.gaps), result.pending_count, result.failure, int(result.deferred), round_id, family)).rowcount
        if changed != 1:
            raise ValueError("company_sync_step_acknowledgement_missing")

    def _can_verify_document(self, connection: SQLiteConnection, intent: CompanyDocumentRequestIntent) -> bool:
        if intent.transfer is not None or (
            intent.status not in (200, 206) and intent.retry is None and intent.unobserved_origin != intent.attempt
        ):
            return False
        check = self._io_budget.check if self._io_budget is not None else None
        if ReadCompanyDocumentRequest(connection, intent.round_id, self._document_response_path, check) != intent:
            return False
        if intent.retry is not None:
            return True
        # An interrupted verification with no observed failure never authorizes a further GET.
        markers = connection.run("SELECT gaps FROM company_sync_step WHERE round_id=? AND family='announcements' AND step=?",
                                 (intent.round_id, intent.step)).require_one()[0]
        return not any(gap.startswith(DOCUMENT_VERIFICATION_ORIGIN_PREFIX) for gap in JournalStrings(markers or "[]"))

    @contextmanager
    def verify_document_request(
        self, intent: CompanyDocumentRequestIntent, retry_after: Callable[[], datetime],
    ) -> Iterator[Callable[[CompanySyncStepResult], bool] | None]:
        """Only an actual new GET creates its step and consumes its own allowance."""
        if self._verification is not None:
            raise ValueError("company_document_verification_already_running")
        with self._session(self.path, SQLiteConnectionOptions(read_only=True), sqlite_policy=self._sqlite_policy) as connection:
            allowed = self._can_verify_document(connection, intent)
        if not allowed:
            yield None
            return
        family = CompanySyncFamily.ANNOUNCEMENTS

        def finish(result: CompanySyncStepResult) -> bool:
            if self._executing != (intent.round_id, family, intent.step + 1):
                return False
            if result.failure is not None:
                with self._session(self.path, sqlite_policy=self._sqlite_policy) as connection, self._write_transaction(connection):
                    closed = connection.run("SELECT complete FROM company_sync_step WHERE round_id=? AND family=? AND step=?",
                                            (intent.round_id, family.value, intent.step + 1)).require_one()[0]
                    if not closed:
                        self._finish(connection, intent.round_id, family.value, result)
                self._executing = None
            else:
                current = self.document_request(intent.round_id)
                if current is None or current.step != intent.step + 1 or current.transfer is None:
                    raise ValueError("company_document_verification_receipt_missing")
                self.confirm_document_recovery(current, result)
            return True

        self._verification = intent, retry_after
        try:
            yield finish
        finally:
            self._verification = None

    def _start_document_verification(self, connection: SQLiteConnection, request: HttpRequest,
                                     intent: CompanyDocumentRequestIntent) -> tuple[str, CompanySyncFamily, int]:
        if (request.method != "GET" or request.body is not None or CompanySyncRequestHash("GET", request.url) != intent.request_hash
            or not self._can_verify_document(connection, intent)):
            raise ValueError("company_document_verification_intent_changed")
        family = CompanySyncFamily.ANNOUNCEMENTS
        previous = connection.run("SELECT complete FROM company_sync_step WHERE round_id=? AND family=? AND step=?",
                                  (intent.round_id, family.value, intent.step)).require_one()
        if not previous[0]:
            self._finish(connection, intent.round_id, family.value, CompanySyncStepResult(False, False,
                gaps=("source_attempt_unconfirmed",), failure="source_attempt_unconfirmed"))
        step = intent.step + 1
        connection.run("""INSERT INTO company_sync_step(round_id,family,step,state_hash,source_required,gaps)
            VALUES(?,?,?,?,1,?)""", (intent.round_id, family.value, step, intent.state_hash,
            json.dumps((f"{DOCUMENT_VERIFICATION_ORIGIN_PREFIX}{intent.original_step}",))))
        return intent.round_id, family, step

    def authorize_request(self, request: HttpRequest) -> None:
        executing = self._executing
        with (
            self._session(self.path, sqlite_policy=self._sqlite_policy) as connection,
            self._write_transaction(connection) as transaction,
        ):
            if self._verification is not None:
                executing = self._start_document_verification(connection, request, self._verification[0])
            if executing is None:
                raise ValueError("company_sync_request_outside_source_step")
            round_id, family, step = executing
            row = connection.run("SELECT source_required,complete,state_hash FROM company_sync_step WHERE round_id=? AND family=? AND step=?", (round_id, family.value, step)).require_one()
            if not row[0] or row[1]:
                raise ValueError("company_sync_request_outside_source_step")
            maximum = connection.run("SELECT max_source_calls FROM company_sync_round WHERE round_id=? AND active=1", (round_id,)).require_one()[0]
            used, unknown = self._request_counts(connection, round_id)
            if maximum != _UNLIMITED_REQUESTS and used >= maximum:
                raise CompanySourceBudgetError("company_sync_source_budget_exhausted")
            request_hash = CompanySyncRequestHash(request.method, request.url, request.body)
            host = urlsplit(request.url).hostname or ""
            if family is CompanySyncFamily.ANNOUNCEMENTS and request.method == "POST" and host == _DIRECTORY_HOST:
                unsettled = connection.run("""
                    SELECT 1 FROM company_sync_request r JOIN company_sync_round old USING(round_id)
                    JOIN company_sync_step s USING(round_id,family,step)
                    WHERE old.active=0 AND r.family=? AND r.observed=0 AND r.host=? AND r.method='POST'
                      AND s.failure='source_attempt_unconfirmed' AND (r.request_hash=? OR s.state_hash=?) LIMIT 1
                    """, (family.value, host, request_hash, row[2])).fetchone()
                if unsettled is not None:
                    raise UnconfirmedDirectoryRequestError("previous_directory_attempt_unconfirmed")
            connection.run("""INSERT INTO company_sync_request(round_id,family,step,request_hash,host,method)
                VALUES(?,?,?,?,?,?)""", (round_id, family.value, step,
                request_hash, host, request.method))
            # The journal owns the one running attempt. Project the committed
            # reservation before the I/O context checks its deadline again.
            transaction.commit()
            self._executing = executing
            if self._observe_requests is not None:
                limit = None if maximum == _UNLIMITED_REQUESTS else maximum
                self._report_requests(CompanyRequestProgress(round_id, limit, used + 1, unknown + 1))

    def retain_directory_response(self, request: HttpRequest, response: HttpResponse) -> None:
        """Save only the complete response bound to the current reserved directory request."""
        executing = self._executing
        if (executing is None or executing[1] is not CompanySyncFamily.ANNOUNCEMENTS or request.method != "POST"
            or request.url != CNINFO_DIRECTORY_URL or request.body is None or response.status_code != 200
            or not 0 < len(response.content) <= _DIRECTORY_RESPONSE_LIMIT):
            return
        round_id, family, step = executing
        request_hash = CompanySyncRequestHash(request.method, request.url, request.body)
        with self._session(self.path, SQLiteConnectionOptions(read_only=True), sqlite_policy=self._sqlite_policy) as connection:
            row = connection.run("""SELECT r.attempt,s.state_hash FROM company_sync_request r
                JOIN company_sync_step s USING(round_id,family,step)
                WHERE r.round_id=? AND r.family=? AND r.step=? AND r.request_hash=? AND r.observed=0
                    AND s.complete=0 ORDER BY r.attempt DESC LIMIT 1""",
                (round_id, family.value, step, request_hash)).require_one()
        AtomicWriteJson(self._directory_response_path, {
            "round_id": round_id, "step": step, "attempt": row[0], "request_hash": request_hash, "state_hash": row[1],
            "request_body": base64.b64encode(request.body).decode("ascii"),
            "response_content": base64.b64encode(response.content).decode("ascii"),
            "content_hash": hashlib.sha256(response.content).hexdigest(), "encoding": response.encoding,
        })

    @property
    def _directory_response_path(self) -> Path:
        return self.path.with_name(self.path.name + ".directory-response.json")

    def directory_response(self, round_id: str) -> CompanyDirectoryResponseReceipt | None:
        check = self._io_budget.check if self._io_budget is not None else None
        receipt = _read_directory_receipt(self._directory_response_path, check=check)
        if receipt is None or receipt.round_id != round_id:
            return None
        with self._session(self.path, SQLiteConnectionOptions(read_only=True), sqlite_policy=self._sqlite_policy) as connection:
            return receipt if _directory_recovery_step(connection, receipt) is not None else None

    def confirm_directory_recovery(self, receipt: CompanyDirectoryResponseReceipt, result: CompanySyncStepResult) -> None:
        if result.source_calls or not result.can_continue or result.failure is not None:
            raise ValueError("company_directory_recovery_result_invalid")
        check = self._io_budget.check if self._io_budget is not None else None
        if _read_directory_receipt(self._directory_response_path, check=check) != receipt:
            raise ValueError("company_directory_recovery_receipt_changed")
        family = CompanySyncFamily.ANNOUNCEMENTS.value
        with (
            self._session(self.path, sqlite_policy=self._sqlite_policy) as connection,
            self._write_transaction(connection) as transaction,
        ):
            recovered_step = _directory_recovery_step(connection, receipt)
            if recovered_step is None:
                raise ValueError("company_directory_recovery_intent_changed")
            was_complete, was_observed = recovered_step
            previous = self._request_progress(connection, receipt.round_id)
            connection.run("""UPDATE company_sync_request SET observed=1,status=200
                WHERE attempt=? AND round_id=?""", (receipt.attempt, receipt.round_id))
            if was_complete:
                audit_gap = f"{DIRECTORY_RECOVERY_GAP_PREFIX}{receipt.step}"
                recovery_hash = CanonicalDigest((receipt.request_hash, receipt.state_hash, hashlib.sha256(receipt.response_content).hexdigest()))
                connection.run("""INSERT INTO company_sync_step(round_id,family,step,state_hash,source_required)
                    VALUES(?,?,?,?,0)""", (receipt.round_id, family, receipt.step + 1, recovery_hash))
                result = replace(result, gaps=(*result.gaps, audit_gap))
            self._finish(connection, receipt.round_id, family, result)
            transaction.commit()
            if previous is not None:
                self._report_requests(replace(previous, unknown=previous.unknown - int(not was_observed)))
        self._executing = None

    @property
    def _document_response_path(self) -> Path:
        return self.path.with_name(self.path.name + ".document-response.json")

    def retain_document_response(self, item: Disclosure, status: int, size: int, digest: bytes) -> None:
        executing = self._executing
        if (executing is None or executing[1] is not CompanySyncFamily.ANNOUNCEMENTS or status not in (200, 206)
            or item.source != "cninfo" or len(item.codes) != 1 or not item.url.startswith(CNINFO_DOCUMENT_PREFIX)):
            raise ValueError("company_document_transfer_outside_source_step")
        round_id, family, step = executing
        request_hash = CompanySyncRequestHash("GET", item.url)
        with self._session(self.path, SQLiteConnectionOptions(read_only=True), sqlite_policy=self._sqlite_policy) as connection:
            row = connection.run("""SELECT r.attempt,s.state_hash FROM company_sync_request r
                JOIN company_sync_step s USING(round_id,family,step)
                WHERE r.round_id=? AND r.family=? AND r.step=? AND r.request_hash=? AND r.observed=0
                AND s.complete=0 AND r.host='static.cninfo.com.cn' AND r.method='GET'
                ORDER BY r.attempt DESC LIMIT 1""", (round_id, family.value, step, request_hash)).require_one()
            transfer = CompanyDocumentTransfer(item.codes[0], item.identity, item.digest, size, digest)
            RetainCompanyDocumentTransfer(self._document_response_path, CompanyDocumentRequestIntent(
                round_id, step, row[0], request_hash, row[1], status, transfer,
            ))

    def document_request(self, round_id: str) -> CompanyDocumentRequestIntent | None:
        check = self._io_budget.check if self._io_budget is not None else None
        with self._session(self.path, SQLiteConnectionOptions(read_only=True), sqlite_policy=self._sqlite_policy) as connection:
            return ReadCompanyDocumentRequest(connection, round_id, self._document_response_path, check)

    def confirm_document_recovery(self, intent: CompanyDocumentRequestIntent, result: CompanySyncStepResult) -> None:
        if intent.unobserved_origin is not None and (intent.transfer is None or intent.unobserved_origin == intent.attempt):
            raise ValueError("company_document_replacement_receipt_required")
        if result.source_calls or result.accepted_inputs not in (0, 1) or not result.can_continue or result.failure is not None:
            raise ValueError("company_document_recovery_result_invalid")
        check = self._io_budget.check if self._io_budget is not None else None
        family = CompanySyncFamily.ANNOUNCEMENTS.value
        with self._session(self.path, sqlite_policy=self._sqlite_policy) as connection, self._write_transaction(connection) as tx:
            if ReadCompanyDocumentRequest(connection, intent.round_id, self._document_response_path, check) != intent:
                raise ValueError("company_document_recovery_intent_changed")
            complete, observed, step_gaps = connection.run("""SELECT s.complete,r.observed,s.gaps FROM company_sync_request r
                JOIN company_sync_step s USING(round_id,family,step) WHERE r.attempt=?""", (intent.attempt,)).require_one()
            prior = tuple(f"{DOCUMENT_RECOVERY_GAP_PREFIX}{gap[len(DOCUMENT_VERIFICATION_ORIGIN_PREFIX):]}"
                          for gap in JournalStrings(step_gaps or "[]") if gap.startswith(DOCUMENT_VERIFICATION_ORIGIN_PREFIX))
            result = replace(result, gaps=(*result.gaps, *prior))
            previous = self._request_progress(connection, intent.round_id)
            resolved = int(not observed)
            if intent.unobserved_origin is not None:
                # Keep the missing wire observation and both budget charges. Only the new GET has a status.
                changed = connection.run("""UPDATE company_sync_request SET failure=?
                    WHERE round_id=? AND attempt=? AND observed=0 AND status IS NULL AND failure=''""",
                    (DOCUMENT_REPLACED, intent.round_id, intent.unobserved_origin)).rowcount
                if changed != 1:
                    raise ValueError("company_document_replacement_origin_changed")
                resolved += 1
            if not observed:
                connection.run("UPDATE company_sync_request SET observed=1,status=? WHERE attempt=?", (intent.status, intent.attempt))
            if complete:
                connection.run("""INSERT INTO company_sync_step(round_id,family,step,state_hash,source_required)
                    VALUES(?,?,?,?,0)""", (intent.round_id, family, intent.step + 1, CanonicalDigest((
                        intent.request_hash, intent.state_hash, intent.attempt,
                        intent.transfer.payload_hash.hex() if intent.transfer else None,
                    ))))
                result = replace(result, gaps=(*result.gaps, f"{DOCUMENT_RECOVERY_GAP_PREFIX}{intent.step}"))
            self._finish(connection, intent.round_id, family, result)
            tx.commit()
            if previous is not None and resolved:
                self._report_requests(replace(previous, unknown=previous.unknown - resolved))
        self._executing = None

    def observe_attempt(self, attempt: HttpAttempt) -> None:
        executing = self._executing
        if executing is None:
            raise ValueError("company_sync_attempt_outside_source_step")
        round_id, family, step = executing
        with (
            self._session(self.path, sqlite_policy=self._sqlite_policy) as connection,
            self._write_transaction(connection) as transaction,
        ):
            row = connection.run("SELECT attempt,host,method FROM company_sync_request WHERE round_id=? AND family=? AND step=? AND observed=0 ORDER BY attempt DESC LIMIT 1", (round_id, family.value, step)).fetchone()
            if row is None or (row[1], row[2]) != (attempt.host, attempt.method):
                raise ValueError("company_sync_attempt_identity_mismatch")
            previous = self._request_progress(connection, round_id)
            connection.run("UPDATE company_sync_request SET observed=1,status=?,failure=? WHERE attempt=?", (attempt.status_code, attempt.failure[:160], row[0]))
            if self._verification is not None and (reason := CompanyDocumentVerificationRetryFailure(attempt.failure)):
                intent, retry_after = self._verification
                plan_gaps = connection.run("SELECT gaps FROM company_sync_plan WHERE round_id=? AND family=?",
                                           (round_id, family.value)).require_one()[0]
                # The observed failure and its cooldown survive even a crash before the caller returns.
                self._finish(connection, round_id, family.value, CompanySyncStepResult(False, False, failure=reason, gaps=(
                    *JournalStrings(plan_gaps), "document_verification_failed", "document_verification_retry_pending", reason,
                    f"{DOCUMENT_VERIFICATION_ORIGIN_PREFIX}{intent.original_step}",
                    f"{DOCUMENT_RETRY_AT_PREFIX}{retry_after().isoformat()}")))
            transaction.commit()
            if previous is not None:
                self._report_requests(replace(previous, unknown=previous.unknown - 1))
            if attempt.failure and self._observe_request_failure is not None:
                self._observe_request_failure(executing, row[0], attempt)

    def _request_progress(self, connection: SQLiteConnection, round_id: str) -> CompanyRequestProgress | None:
        if self._observe_requests is None:
            return None
        limit = connection.run("SELECT max_source_calls FROM company_sync_round WHERE round_id=?", (round_id,)).require_one()[0]
        used, unknown = self._request_counts(connection, round_id)
        return CompanyRequestProgress(round_id, None if limit == _UNLIMITED_REQUESTS else limit, used, unknown)

    def publication_identity(self) -> str:
        return self._publication_identity()


def _phase_family(value: object) -> CompanySyncFamily:
    try:
        return CompanySyncFamily(value)
    except ValueError as exc:
        raise CompanyDatabaseIncompatibleError(CompanyDatabaseRole.REQUEST_JOURNAL) from exc


def _has_pending_request(connection: SQLiteConnection, round_id: str) -> bool:
    return connection.run("SELECT 1 FROM company_sync_request WHERE round_id=? AND observed=0 AND failure!=? LIMIT 1",
                          (round_id, DOCUMENT_REPLACED)).fetchone() is not None


def _next_ratio_url(family: str, state: CompanySyncPhaseState) -> str | None:
    cursor = state.ratio_cursor
    if (cursor is None or cursor.component != family or cursor.page <= 1
        or cursor.received_rows != (cursor.page - 1) * 500
        or cursor.expected_rows is None or cursor.expected_rows <= cursor.received_rows):
        return None
    return EastmoneyCompanySource.ratio_page_url(cursor)


def _stalled_ratio_page(
    connection: SQLiteConnection, round_id: str, family: str, step: int, state: CompanySyncPhaseState,
) -> bool:
    """Keep the old gap charged. A fresh window may never consume its incomplete page prefix."""
    cursor = state.ratio_cursor
    if cursor is None or cursor.component != family:
        return False
    url: str | None
    if cursor.page == 1:
        # No prefix exists. Only explicit rejection can release a first page,
        # never an interrupted request or a second attempt.
        if cursor.expected_rows is not None or cursor.received_rows:
            return False
        url = EastmoneyCompanySource.ratio_page_url(cursor)
    else:
        url = _next_ratio_url(family, state)
        if url is None:
            return False
    request = CompanySyncRequestHash("GET", url)
    rows = connection.run("""
        SELECT s.step,s.state_hash,s.complete,s.source_required,s.processed,s.can_continue,s.accepted,
               s.failure,s.gaps,r.request_hash,r.host,r.method,r.observed,r.status,r.failure
        FROM company_sync_step s LEFT JOIN company_sync_request r USING(round_id,family,step)
        WHERE s.round_id=? AND s.family=? AND (s.state_hash=? OR r.request_hash=?)
          AND NOT (r.attempt IS NULL AND s.complete=1 AND s.deferred=1 AND s.failure IS NULL
                   AND s.source_required=1 AND s.processed=0 AND s.can_continue=1 AND s.accepted=0)
        ORDER BY s.step LIMIT 3
        """, (round_id, family, state.identity, request)).fetchall()
    max_attempts = 1 if cursor.page == 1 else 2
    if not rows or len(rows) > max_attempts or rows[-1][0] != step or len({row[0] for row in rows}) != len(rows):
        return False
    for index, row in enumerate(rows):
        if tuple(row[1:7]) != (state.identity, 1, 1, 0, 0, 0):
            return False
        if tuple(row[9:]) != (request, urlsplit(url).hostname, "GET", 1, 200, ""):
            return False
        failure, gaps = row[7], JournalStrings(row[8])
        if failure == "source_attempt_unconfirmed" and "source_attempt_unconfirmed" in gaps:
            if len(rows) != 2:
                return False
        elif (failure not in _REJECTED_RATIO_PAGES
              or "supplier_input_rejected" not in gaps or index != len(rows) - 1
              or (len(rows) == 2) != ("ratio_page_retry_exhausted" in gaps)):
            return False
    return True


def _only_backfill(connection: SQLiteConnection, round_id: str, next_cutoff: datetime, *, allow_local_step: bool,
                   latest_only: bool, open_ratios: tuple[CompanySyncPhaseState, ...]) -> bool:
    old = connection.run("SELECT cutoff FROM company_sync_round WHERE round_id=? AND active=1", (round_id,)).fetchone()
    if old is None or next_cutoff <= datetime.fromisoformat(old[0]):
        return False
    next_day = next_cutoff.astimezone(ZoneInfo("Asia/Shanghai")).date() > datetime.fromisoformat(old[0]).date()
    if not latest_only and not next_day:
        return False
    if _has_pending_request(connection, round_id):
        return False
    if open_ratios and (not latest_only or not next_day):
        return False
    remaining = len(open_ratios)
    for family in ("financial", "pledge", "unlock", "announcements"):
        row = connection.run("""SELECT complete,processed,can_continue,failure,source_required,accepted,gaps,step
            FROM company_sync_step
            WHERE round_id=? AND family=? ORDER BY step DESC LIMIT 1""", (round_id, family)).fetchone()
        if row is None:
            return False
        complete, processed, can_continue, failure, source_required, accepted, gaps, step = row
        page = next((state for state in open_ratios
                     if state.ratio_cursor is not None and state.ratio_cursor.component == family), None)
        if page is not None:
            if not _stalled_ratio_page(connection, round_id, family, step, page):
                return False
            remaining -= 1
            continue
        expected = (1, 0, 1, None) if family == "announcements" else (1, 1, 0, None)
        if (complete, processed, can_continue, failure) == expected:
            continue
        if open_ratios and family == "announcements" and (complete, processed, can_continue, failure) == (1, 1, 0, None):
            continue
        # A rejected page cannot close the old batch. Only an observed rejection
        # may give way to an independent financial window on a later day.
        if not (
            family == "financial" and next_day and (complete, processed, can_continue) == (1, 0, 0)
            and failure in {"company_financial_source_time_invalid", "company_round_total_changed"}
            and source_required and accepted == 0 and "supplier_input_rejected" in JournalStrings(gaps)
        ):
            return False
        receipt = connection.run("""SELECT 1 FROM company_sync_request
            WHERE round_id=? AND family='financial' AND step=? AND observed=1 AND status=200 AND failure='' LIMIT 1""",
            (round_id, step)).fetchone()
        if receipt is None:
            return False
    if remaining:
        return False
    annual = connection.run("""SELECT complete,failure FROM company_sync_step WHERE round_id=? AND family='annual_income'
        ORDER BY step DESC LIMIT 1""", (round_id,)).fetchone()
    if annual is not None and tuple(annual) != (1, None):
        return False
    pending = connection.run("SELECT family,source_required FROM company_sync_step WHERE round_id=? AND complete=0", (round_id,)).fetchall()
    return not pending or allow_local_step and len(pending) == 1 and tuple(pending[0]) == ("fields", 0)


def _validate_unfinished_families(connection: SQLiteConnection) -> None:
    for (family,) in connection.run("""
        SELECT plan.family FROM company_sync_round round JOIN company_sync_plan plan USING(round_id)
        WHERE round.active=1
        """):
        _phase_family(family)


def _read_directory_receipt(
    path: Path, *, check: Callable[[], None] | None,
) -> CompanyDirectoryResponseReceipt | None:
    try:
        with OpenRegularFile(path, maximum_bytes=_DIRECTORY_RESPONSE_LIMIT * 2, check=check) as stream:
            payload: object = json.loads(stream.read())
        if not isinstance(payload, dict) or payload.keys() != {
            "round_id", "step", "attempt", "request_hash", "state_hash", "request_body", "response_content", "content_hash", "encoding",
        }:
            return None
        round_id, step, attempt = payload["round_id"], payload["step"], payload["attempt"]
        request_hash, state_hash = payload["request_hash"], payload["state_hash"]
        request_body, response_content, content_hash, encoding = (
            payload["request_body"], payload["response_content"], payload["content_hash"], payload["encoding"],
        )
        if (
            not isinstance(round_id, str) or not isinstance(request_hash, str) or not isinstance(state_hash, str)
            or type(step) is not int or step <= 0 or type(attempt) is not int or attempt <= 0
            or not isinstance(request_body, str) or not isinstance(response_content, str)
            or not isinstance(content_hash, str) or not isinstance(encoding, str) or not 1 <= len(encoding) <= 64
        ):
            return None
        body = base64.b64decode(request_body, validate=True)
        content = base64.b64decode(response_content, validate=True)
        if (CompanySyncRequestHash("POST", CNINFO_DIRECTORY_URL, body) != request_hash
            or not 0 < len(content) <= _DIRECTORY_RESPONSE_LIMIT or hashlib.sha256(content).hexdigest() != content_hash):
            return None
        return CompanyDirectoryResponseReceipt(round_id, step, attempt, request_hash, state_hash, body, content, encoding)
    except (FileNotFoundError, ValueError):
        return None


def _directory_recovery_step(
    connection: SQLiteConnection, receipt: CompanyDirectoryResponseReceipt,
) -> tuple[bool, bool] | None:
    row = connection.run("""SELECT s.complete,r.observed FROM company_sync_request r
        JOIN company_sync_step s USING(round_id,family,step) JOIN company_sync_round active USING(round_id)
        WHERE r.round_id=? AND r.family='announcements' AND r.step=? AND r.attempt=? AND r.request_hash=?
          AND s.state_hash=? AND s.source_required=1 AND active.active=1
          AND r.host=? AND r.method='POST' AND r.failure='' AND (r.observed=0 OR r.status=200)
          AND (s.complete=0 OR (s.failure='source_attempt_unconfirmed' AND s.can_continue=0))
          AND s.step=(SELECT MAX(last.step) FROM company_sync_step last WHERE last.round_id=r.round_id AND last.family=r.family)
          AND r.attempt=(SELECT MAX(last.attempt) FROM company_sync_request last
              WHERE last.round_id=r.round_id AND last.family=r.family AND last.step=r.step)
          AND NOT EXISTS(SELECT 1 FROM company_sync_request unknown WHERE unknown.round_id=r.round_id
              AND unknown.family=r.family AND unknown.observed=0 AND unknown.failure!=? AND unknown.attempt!=r.attempt)
          AND NOT EXISTS(SELECT 1 FROM company_sync_step pending WHERE pending.round_id=r.round_id
              AND pending.complete=0 AND (pending.family!='announcements' OR pending.step!=s.step))""",
        (receipt.round_id, receipt.step, receipt.attempt, receipt.request_hash, receipt.state_hash, _DIRECTORY_HOST, DOCUMENT_REPLACED)).fetchone()
    return None if row is None else (bool(row[0]), bool(row[1]))


__all__ = [
    "COMPANY_SYNC_JOURNAL_SCHEMA",
    "ReadCompanySyncActivePlan",
    "SQLiteCompanySyncRoundJournal",
]
