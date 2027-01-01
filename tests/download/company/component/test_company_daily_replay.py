"""A frozen financial comparison must not promote the candidate or repair gaps."""

import hashlib
import json
import sqlite3
from dataclasses import replace
from datetime import date, timedelta
from pathlib import Path

import pytest

from scripts.core.cli import Main
from scripts.download.company.company_daily_replay import CompanyReplayDatabaseError, ReplayCompanyDaily
from tests.helpers.download.company.normalized_round import FinancialObservation, FinancialPage
from tests.helpers.download.company.sync_runtime import BuildCompanyRuntime
from tests.helpers.download.company.sync_scope import SYNC_SCOPE
from tests.helpers.shared.configuration import SQLitePolicyFixture
from trader.download.application.company_financial_producer import ResolveCompanyFinancialScoringQuery
from trader.download.domain.company_evidence import Disclosure, StructuredCompanyQuery
from trader.download.domain.company_sync import CompanyFinancialRequestIdentity, CompanySyncFamily, CompanySyncPhasePlan
from trader.infra.settings.data_paths import DataPaths
from trader.infra.sqlite_connection import SQLiteSession
from trader.infra.sqlite_publication import PublishSQLiteFile


class _Paths(DataPaths):
    @property
    def company_sync(self):
        return self.root / "company/journal.sqlite3"

    @property
    def company(self):
        return self.root / "company/formal.sqlite3"


def _snapshot(tmp_path, *, complete_previous=False):
    paths = _Paths(tmp_path)
    runtime, reader, _, physical = BuildCompanyRuntime(paths.company.parent)
    scope = SYNC_SCOPE
    now = scope.cutoff
    runtime.initialize(scope.codes, now)
    runtime.material.set_population(scope.codes)
    latest = FinancialObservation(at=now - timedelta(days=20), cutoff=now, eps=None, parent=None)
    previous = FinancialObservation(at=now - timedelta(days=85), cutoff=now, period=date(2026, 6, 30),
                                    eps=3.0 if complete_previous else None)
    window = StructuredCompanyQuery("financial", now.date() - timedelta(days=365), now.date())
    # An already admitted newer partial report and a provider lagging on its next query.
    runtime.normalized.accept(window, FinancialPage(previous, latest), scope.codes, now)
    runtime.normalized.normalize(window, scope.codes, now)
    runtime.normalized.publish_normalized(window, scope.codes, now)
    query = ResolveCompanyFinancialScoringQuery(now)
    runtime.normalized.accept(query, FinancialPage(previous), scope.codes, now)
    old = Disclosure("cninfo", "original", scope.codes, "2026年半年度报告", previous.source_notice_at,
                     "https://example.test/old.pdf", "a" * 64)
    runtime.material.register_disclosures((old,))
    with SQLiteSession(paths.company_sources) as raw:
        day = old.published_at.date().isoformat()
        raw.run("INSERT INTO coverage VALUES(?,?,?,?)", ("sse", day, day, old.published_at.isoformat()))
        raw.run("INSERT INTO company_document_requirements SELECT id FROM disclosures WHERE source_key=?", (old.identity,))
    runtime.inputs.freeze_latest_announcement_windows(scope.identity, now, ("sse",))
    plans = tuple(CompanySyncPhasePlan(family, CompanyFinancialRequestIdentity(query, "observations")
                  if family is CompanySyncFamily.FINANCIAL else "b" * 64) for family in scope.families)
    runtime.journal.begin(scope, plans, max_source_calls=0, latest_only=True)
    runtime.facts.publish_file()

    def replay(expected=None):
        return ReplayCompanyDaily(paths, sqlite_policy=SQLitePolicyFixture(),
                                  extraction_hash=runtime.facts.extraction_hash, expected=expected)

    return paths, runtime, reader, physical, old, replay


def _digests(paths):
    return {p.name: hashlib.sha256(p.read_bytes()).hexdigest() for p in paths.company.parent.glob("*.sqlite3*")}


@pytest.mark.parametrize("corrupt", (False, True))
def test_invalid_snapshot_preserves_cause_and_writes_only_a_safe_failure(tmp_path, capsys, corrupt):
    paths = DataPaths(tmp_path / "external-copy")
    paths.company.parent.mkdir(parents=True)
    policy = SQLitePolicyFixture()
    for path in (paths.company, paths.company_sources, paths.company_sync):
        with SQLiteSession(path, sqlite_policy=policy) as database:
            database.run("CREATE TABLE private_payload(secret TEXT)")
    PublishSQLiteFile(paths.company, sqlite_policy=policy)
    if corrupt:
        paths.company_sync.write_bytes(b"private_payload" * 64)
    frozen = _digests(paths)
    with pytest.raises(CompanyReplayDatabaseError, match="^company_replay_database_unreadable$") as failure:
        ReplayCompanyDaily(paths, sqlite_policy=policy, extraction_hash=b"x" * 32)
    assert isinstance(failure.value.__cause__, sqlite3.Error)
    report = tmp_path / "failure.json"
    assert Main(["download", "company", "daily-replay", "--report", str(report),
                 "--", "--data-root", str(paths.root)]) == 1
    captured = capsys.readouterr()
    payload = report.read_text(encoding="utf-8")
    assert json.loads(payload)["status"] == "failed"
    assert json.loads(payload)["error"] == "CompanyReplayDatabaseError"
    for detail in ("Traceback", "private_payload", "sqlite_schema_unsupported", str(tmp_path)):
        assert detail not in payload + captured.out + captured.err
    assert _digests(paths) == frozen


def test_replay_freezes_both_decisions_and_reopens_after_a_correction(tmp_path):
    paths, runtime, reader, physical, old, replay = _snapshot(tmp_path)
    before = _digests(paths)
    first = replay()
    assert first == replay(first["input_sha256"])
    assert before == _digests(paths)
    assert first["financial"]["older_targets"] == first["inventory"]["pending_inside_increment"] == 1
    assert first["baseline"]["pending_registered_documents"] == 1
    assert first["candidate"]["pending_registered_documents"] == 0
    assert first["additional_deferred_targets"] == first["additional_deferred_inside_increment"] == 1
    assert not first["production_enabled"] and not first["performance_verified"] and first["download_bytes"] is None
    assert runtime.material.pending_registered_documents(SYNC_SCOPE.codes, SYNC_SCOPE.cutoff) == 1
    assert reader.read(SYNC_SCOPE.codes)[0].latest_financial.parent_net_profit is None

    runtime.material.register_disclosures((replace(
        old, identity="joint", title="关于更正2026年半年度报告及2026年第一季度报告的公告", digest="f" * 64,
    ),))
    with pytest.raises(ValueError, match="company_replay_snapshot_mismatch"):
        replay(first["input_sha256"])
    revised = replay()
    assert revised["candidate"] == revised["baseline"]
    assert revised["annual"] == first["annual"]
    with SQLiteSession(paths.company_sources) as raw:
        raw.run("UPDATE company_round_intent SET confirmed_content_hash=?", (b"x" * 32,))
    with pytest.raises(ValueError, match="company_replay_publication_unverified"):
        replay()
    assert not physical


def test_retry_and_mixed_risk_remain_pending_in_both_decisions(tmp_path):
    paths, runtime, _, physical, old, replay = _snapshot(tmp_path)
    with SQLiteSession(paths.company_sources) as raw:
        raw.run("""INSERT INTO document_retries(disclosure_id,record_hash,retry_policy_id,failure,attempted_at,retry_at,attempts)
                   SELECT id,record_hash,'rule','connection_error',published_at,?,1 FROM disclosures WHERE source_key=?""",
                ((SYNC_SCOPE.cutoff + timedelta(minutes=1)).isoformat(), old.identity))
    report = replay()
    assert report["candidate"] == report["baseline"]
    assert report["inventory"]["retry_records"] == 1
    runtime.material.register_disclosures((replace(
        old, title="关于2026年半年度报告及收到立案告知书的公告", digest="c" * 64,
    ),))
    changed = replay()
    assert changed["inventory"]["registered_reports"] == 0
    assert changed["candidate"] == changed["baseline"]
    assert changed["candidate"]["pending_registered_documents"] == 1
    assert not physical


def test_candidate_protects_the_complete_scoring_period_and_refuses_changed_windows(tmp_path):
    paths, _, reader, physical, _, replay = _snapshot(tmp_path, complete_previous=True)
    current = reader.read(SYNC_SCOPE.codes)[0]
    assert current.financial.report_date < current.latest_financial.report_date
    report = replay()
    assert report["candidate"] == report["baseline"]
    assert report["candidate"]["pending_registered_documents"] == 1
    with SQLiteSession(paths.company_sources) as raw:
        raw.run("UPDATE company_source_task SET input_hash=? WHERE family='latest_announcement_window:sse'", ("0" * 64,))
    with pytest.raises(ValueError, match="company_latest_announcement_window_invalid"):
        replay()
    wal = Path(f"{paths.company_sources}-wal")
    wal.write_bytes(b"not checkpointed")
    with pytest.raises(ValueError, match="company_replay_checkpoint_required"):
        replay()
    assert not physical
