"""The incremental journal view follows committed steps, exact receipts and external commits."""

import multiprocessing
import os
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
from dataclasses import replace
from multiprocessing.process import BaseProcess
from pathlib import Path
from threading import Event
from time import monotonic

import pytest

from tests.helpers.download.company.sync_scope import SYNC_SCOPE
from tests.helpers.shared.configuration import SQLitePolicyFixture
from trader.download.domain.company_sync import (
    CompanySourceBudgetError,
    CompanySyncFamily,
    CompanySyncInterrupted,
    CompanySyncPhasePlan,
    CompanySyncPhaseState,
    CompanySyncStepResult,
)
from trader.download.entrypoints.company_evidence_progress import CompanyRoundProgress
from trader.download.entrypoints.sync_progress import SyncProgress
from trader.download.infra.company_journal_projection import CompanyJournalProjection
from trader.download.infra.company_sync_io import CompanySyncIoBudget
from trader.download.infra.company_sync_journal import SQLiteCompanySyncRoundJournal
from trader.infra.http_contracts import HttpAttempt, HttpRequest
from trader.infra.sqlite_connection import SQLiteSession, SQLiteTransaction


def _interrupt_request_update(path: Path) -> None:
    with SQLiteSession(path) as connection:
        connection.run("PRAGMA cache_size=2")
        with SQLiteTransaction(connection):
            connection.run("UPDATE company_sync_request SET observed=1, request_hash=zeroblob(262144)")
            os._exit(23)


def _expect_interrupted_writer(process: BaseProcess, timeout: float) -> None:
    process.start()
    try:
        process.join(timeout)
        assert process.exitcode == 23
    finally:
        if process.is_alive():
            process.kill()
            process.join(5)
        process.close()


def test_startup_recovers_hot_journal_and_keeps_committed_request(tmp_path):
    path = tmp_path / "journal.sqlite3"
    journal = SQLiteCompanySyncRoundJournal(path, sqlite_policy=SQLitePolicyFixture(), publication_identity=lambda: "")
    journal.initialize()
    family = CompanySyncFamily.ANNOUNCEMENTS
    scope = replace(SYNC_SCOPE, families=(family,))
    round_id = journal.begin(scope, (CompanySyncPhasePlan(family, "b" * 64),), max_source_calls=1)
    journal.start(round_id, family, CompanySyncPhaseState("a" * 64, True))
    journal.authorize_request(HttpRequest("POST", "https://example.test/directory", 1))
    # Spill dirty pages and exit without giving SQLite a chance to roll back.
    process = multiprocessing.get_context("spawn").Process(target=_interrupt_request_update, args=(path,))
    _expect_interrupted_writer(process, timeout=10)
    with pytest.raises(sqlite3.OperationalError):
        journal.unfinished_round()
    journal.validate_existing()
    assert journal.unfinished_round().round_id == round_id
    assert journal.source_calls(round_id) == 1
    assert journal.outstanding_has_unobserved_request(round_id, family)


def test_failed_attempts_report_each_committed_receipt_without_url_or_body(tmp_path):
    messages = []
    progress = CompanyRoundProgress(SyncProgress(messages.append, monotonic), monotonic)
    journal = SQLiteCompanySyncRoundJournal(
        tmp_path / "journal.sqlite3",
        sqlite_policy=SQLitePolicyFixture(),
        publication_identity=lambda: "",
        observe_requests=progress.observe_requests,
        observe_request_failure=progress.observe_request_failure,
    )
    journal.initialize()
    family = CompanySyncFamily.ANNOUNCEMENTS
    scope = replace(SYNC_SCOPE, families=(family,))
    round_id = journal.begin(scope, (CompanySyncPhasePlan(family, "b" * 64),), max_source_calls=3)
    journal.start(round_id, family, CompanySyncPhaseState("a" * 64, True))
    request = HttpRequest("POST", "https://example.test/private?key=secret", 10, body=b"payload")
    journal.authorize_request(request)
    with pytest.raises(ValueError, match="company_sync_attempt_identity_mismatch"):
        journal.observe_attempt(HttpAttempt("other.test", "POST", 1, 0, None, "timeout"))
    assert not messages
    journal.observe_attempt(HttpAttempt("example.test", "POST", 8.125, 2000, 200, "timeout"))
    journal.authorize_request(request)
    journal.observe_attempt(HttpAttempt("example.test", "POST", 0.2, 0, None, "connection_failed"))
    journal.authorize_request(request)
    journal.observe_attempt(HttpAttempt("example.test", "POST", 0.3, 1234, 200, ""))

    assert journal.source_calls(round_id) == 3
    assert not journal.outstanding_has_unobserved_request(round_id, family)
    assert len(messages) == 2 and all(message.immediate and not message.heartbeat for message in messages)
    first, second = (" ".join(field.text for field in message.fields) for message in messages)
    assert all(part in first for part in (
        round_id[:12], "巨潮公告第1步", "第1次", "example.test", "[timeout]", "HTTP 状态 200", "8.125秒", "2000字节",
    ))
    assert all(part in second for part in ("第2次", "[connection_failed]", "HTTP 状态 未取得", "0字节"))
    assert all(part not in first + second for part in ("private", "secret", "payload"))


@pytest.mark.parametrize("mode", ("wal", "released", "cancelled", "diagnostic"))
def test_receipt_commit_with_a_real_reader_never_reissues_the_request(tmp_path, mode, monkeypatch):
    path = tmp_path / "journal.sqlite3"
    policy = replace(SQLitePolicyFixture(), connection_timeout_seconds=0.04)
    cancel, reader_ready, release = Event(), Event(), Event()
    budget = CompanySyncIoBudget(deadline=monotonic() + 5 if mode == "diagnostic" else None,
                                 monotonic=monotonic, cancel_requested=cancel.is_set)
    journal = SQLiteCompanySyncRoundJournal(path, sqlite_policy=policy, publication_identity=lambda: "", io_budget=budget)
    journal.initialize()
    family = CompanySyncFamily.ANNOUNCEMENTS
    scope = replace(SYNC_SCOPE, families=(family,))
    request = HttpRequest("POST", "https://example.test/directory", 1)

    def hold_read_snapshot():
        with SQLiteSession(path, sqlite_policy=policy) as reader, SQLiteTransaction(reader):
            assert reader.run("PRAGMA journal_mode").require_one()[0] == ("wal" if mode == "wal" else "delete")
            assert reader.run("SELECT observed FROM company_sync_request").require_one()[0] == 0
            reader_ready.set()
            assert release.wait(5)
            assert reader.run("SELECT observed FROM company_sync_request").require_one()[0] == 0

    statements = []
    def trace(statement):
        statements.append(statement)
        if statement == "COMMIT" and statements.count("COMMIT") == 2:
            if mode == "released":
                release.set()
            elif mode == "cancelled":
                cancel.set()

    # Exercise the native rollback-journal wait/retry on stand-alone writes too.
    with journal.writer_session() if mode in {"wal", "diagnostic"} else nullcontext():
        round_id = journal.begin(scope, (CompanySyncPhasePlan(family, "b" * 64),), max_source_calls=None)
        journal.start(round_id, family, CompanySyncPhaseState("a" * 64, True))
        journal.authorize_request(request)
        transaction = journal._write_transaction
        def traced_transaction(connection):
            connection.observe_statements(trace)
            return transaction(connection)
        monkeypatch.setattr(journal, "_write_transaction", traced_transaction)
        with ThreadPoolExecutor(max_workers=1) as worker:
            future = worker.submit(hold_read_snapshot)
            try:
                assert reader_ready.wait(5)
                attempt = HttpAttempt("example.test", "POST", 0.1, 120, 200, "")
                if mode == "wal":
                    journal.observe_attempt(attempt)
                    assert statements.count("COMMIT") == 1
                    assert not journal.outstanding_has_unobserved_request(round_id, family)
                elif mode == "released":
                    journal.observe_attempt(attempt)
                    assert statements.count("COMMIT") >= 2
                elif mode == "cancelled":
                    with pytest.raises(CompanySyncInterrupted):
                        journal.observe_attempt(attempt)
                    assert statements.count("ROLLBACK") == 1
                else:
                    # A bounded diagnostic retains its original single-operation wait.
                    with pytest.raises(sqlite3.OperationalError, match="database is locked"):
                        journal.observe_attempt(attempt)
            finally:
                release.set()
                cancel.clear()
                future.result(timeout=5)
        if mode != "diagnostic":
            assert sum(sql.startswith("UPDATE company_sync_request SET observed=1") for sql in statements) == 1
        assert journal.source_calls(round_id) == 1
        assert journal.outstanding_has_unobserved_request(round_id, family) is (mode in {"cancelled", "diagnostic"})


def _stop_after_journal_commit(path, observed):
    policy = SQLitePolicyFixture()
    journal = SQLiteCompanySyncRoundJournal(path, sqlite_policy=policy, publication_identity=lambda: "")
    journal.initialize()
    family = CompanySyncFamily.ANNOUNCEMENTS
    scope = replace(SYNC_SCOPE, families=(family,))
    with journal.writer_session():
        assert journal._writer.run("PRAGMA synchronous").require_one()[0] == 2
        round_id = journal.begin(scope, (CompanySyncPhasePlan(family, "b" * 64),), max_source_calls=1)
        journal.start(round_id, family, CompanySyncPhaseState("a" * 64, True))
        journal.authorize_request(HttpRequest("POST", "https://example.test/directory", 1))
        if observed:
            journal.observe_attempt(HttpAttempt("example.test", "POST", 0.1, 120, 200, ""))
        os._exit(23)


@pytest.mark.parametrize("observed", (False, True))
def test_wal_budget_survives_process_exit_before_writer_close(tmp_path, observed):
    path = tmp_path / "journal.sqlite3"
    process = multiprocessing.get_context("spawn").Process(target=_stop_after_journal_commit, args=(path, observed))
    _expect_interrupted_writer(process, timeout=15)
    assert path.with_name(path.name + "-wal").stat().st_size > 0
    journal = SQLiteCompanySyncRoundJournal(path, sqlite_policy=SQLitePolicyFixture(), publication_identity=lambda: "")
    journal.validate_existing()
    resume = journal.unfinished_round()
    family = CompanySyncFamily.ANNOUNCEMENTS
    assert resume.source_calls == resume.max_source_calls == 1
    assert journal.outstanding_has_unobserved_request(resume.round_id, family) is not observed
    with journal.writer_session():
        journal.finish(resume.round_id, family, CompanySyncStepResult(False, True, source_calls=1))
        journal.start(resume.round_id, family, CompanySyncPhaseState("c" * 64, True))
        with pytest.raises(CompanySourceBudgetError, match="company_sync_source_budget_exhausted"):
            journal.authorize_request(HttpRequest("POST", "https://example.test/next", 1))
        assert journal.source_calls(resume.round_id) == 1


def test_cached_writer_and_independent_reader_follow_recovery_external_update_and_rollback(tmp_path):
    path = tmp_path / "journal.sqlite3"
    policy = SQLitePolicyFixture()
    journal = SQLiteCompanySyncRoundJournal(path, sqlite_policy=policy, publication_identity=lambda: "")
    journal.initialize()
    family = CompanySyncFamily.ANNOUNCEMENTS
    scope = replace(SYNC_SCOPE, families=(family,))
    round_id = journal.begin(scope, (CompanySyncPhasePlan(family, "a" * 64),), max_source_calls=None)
    with SQLiteSession(path, sqlite_policy=policy) as owner, SQLiteSession(path, sqlite_policy=policy) as external:
        candidate = CompanyJournalProjection(owner)
        def check(used, unknown, error, gaps, accepted, changed):
            reference = journal.family(round_id, family)
            with SQLiteTransaction(owner):
                result = candidate.family(round_id, family)
                assert candidate.request_counts(round_id) == (used, unknown)
            assert result == reference and result is not None
            assert (result.source_calls, result.unknown_attempts, result.accepted_inputs) == (used, unknown, accepted)
            assert (result.result.failure, result.result.gaps, result.result.changed_codes) == (error, gaps, changed)

        def step(connection, seq, key, gaps, failure, accepted, codes="[]", deferred=0):
            connection.run("INSERT INTO company_sync_step VALUES(?,?,?,?,1,1,0,1,?,?,?,NULL,?,?)",
                (round_id, family.value, seq, key, accepted, codes, gaps, failure, deferred))

        with SQLiteTransaction(owner):
            step(owner, 1, "first", '["source_attempt_unconfirmed"]', "source_attempt_unconfirmed", 0)
            owner.run("INSERT INTO company_sync_request VALUES(1,?,?,?,?, 'www.cninfo.com.cn','POST',0,NULL,'')",
                (round_id, family.value, 1, "x"))
        check(1, 1, "source_attempt_unconfirmed", ("source_attempt_unconfirmed",), 0, ())
        with SQLiteTransaction(owner):
            owner.run("UPDATE company_sync_request SET observed=1,status=200 WHERE attempt=1")
            step(owner, 2, "recovered", '["directory_response_recovered:1"]', None, 2, '["600001"]')
        check(1, 0, None, (), 2, ("600001",))
        with SQLiteTransaction(owner) as transaction:
            step(owner, 3, "aborted", '["phantom"]', "bad", 150)
            transaction.rollback()
        check(1, 0, None, (), 2, ("600001",))
        with SQLiteTransaction(owner):
            step(owner, 3, "document", '["announcement_document_failed"]', "timeout", 0)
            step(owner, 4, "other", '["wait"]', None, None, '["600009"]', 1)
        check(1, 0, "timeout", ("announcement_document_failed", "wait"), None, ("600001",))
        with SQLiteTransaction(owner):
            step(owner, 5, "document", "[]", None, 1, '["600002"]')
        check(1, 0, None, (), None, ("600001", "600002"))
        with SQLiteTransaction(external):
            external.run("UPDATE company_sync_request SET observed=0,status=NULL WHERE attempt=1")
            external.run("UPDATE company_sync_step SET changed_codes='[\"600003\"]' WHERE step=2")
        check(1, 1, None, (), None, ("600002", "600003"))
        with SQLiteTransaction(owner):
            step(owner, 6, "scan", '["announcement_document_failed"]', "disclosure_document_ocr_required", 0)
            step(owner, 7, "other scan", "[]", None, 1)
        check(1, 1, "disclosure_document_ocr_required", ("announcement_document_failed",), None, ("600002", "600003"))
        with SQLiteTransaction(owner):
            step(owner, 8, "scan", '["announcement_document_failed"]', "disclosure_document_ocr_low_quality", 0)
        check(1, 1, "disclosure_document_ocr_low_quality", ("announcement_document_failed",), None, ("600002", "600003"))


def test_writer_rolls_back_failed_reservation_and_observes_external_changes_across_threads(tmp_path, monkeypatch):
    path = tmp_path / "journal.sqlite3"
    policy = SQLitePolicyFixture()
    reports = []
    journal = SQLiteCompanySyncRoundJournal(path, sqlite_policy=policy, publication_identity=lambda: "",
        observe_requests=reports.append)
    journal.initialize()
    family = CompanySyncFamily.FINANCIAL
    scope = replace(SYNC_SCOPE, families=(family,))
    plan = CompanySyncPhasePlan(family, "b" * 64)
    request = HttpRequest("GET", "https://example.test/one", 1)
    def abort(transaction):
        transaction.rollback()
        raise RuntimeError("simulated_commit_failure")
    with journal.writer_session():
        round_id = journal.begin(scope, (plan,), max_source_calls=2)
        journal.start(round_id, family, CompanySyncPhaseState("a" * 64, True))
        with monkeypatch.context() as patch:
            patch.setattr(SQLiteTransaction, "commit", abort)
            with pytest.raises(RuntimeError, match="simulated_commit_failure"):
                journal.authorize_request(request)
        assert journal.source_calls(round_id) == 0 and [(r.used, r.unknown) for r in reports] == [(0, 0)]
        journal.authorize_request(request)
        journal.observe_attempt(HttpAttempt("example.test", "GET", 0.1, 0, 200, ""))
        journal.finish(round_id, family, CompanySyncStepResult(True, False, accepted_inputs=1, pending_count=0))
        assert journal.family(round_id, family).unknown_attempts == 0 and reports[-1].unknown == 0
        with SQLiteSession(path, sqlite_policy=policy) as external:
            external.run("UPDATE company_sync_request SET observed=0,status=NULL WHERE attempt=1")
        with ThreadPoolExecutor(max_workers=1) as workers:
            independent = workers.submit(journal.family, round_id, family).result()
        current = journal.family(round_id, family)
        assert current == independent and current.unknown_attempts == current.source_calls == 1
        assert journal.begin(scope, (plan,), max_source_calls=2) == round_id and reports[-1].unknown == 1
    assert journal.family(round_id, family) == current
