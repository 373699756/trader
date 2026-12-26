"""Incompatible download stores fail before inventory work and remain unchanged."""

from scripts.core.contracts import DiagnosticResult
from scripts.core.projections import BuildReport
from scripts.download.company.cli import BuildParser, ParseOptions
from scripts.download.company.commands import BuildCommands
from scripts.download.company.company_query_audit import AuditCompanyDatabase
from tests.helpers.download.company import company_evidence as fixtures
from tests.helpers.shared.configuration import SQLitePolicyFixture
from trader.infra.sqlite_connection import SQLiteSession


def test_incompatible_databases_are_projected_without_scanning_or_modifying_them(tmp_path, monkeypatch):
    from scripts.download.company import company_query_audit

    collection, formal = tmp_path / "collection.sqlite3", tmp_path / "facts.sqlite3"
    for path in (collection, formal):
        with SQLiteSession(path) as connection:
            connection.run("CREATE TABLE obsolete(value TEXT)")
    before = collection.read_bytes(), formal.read_bytes()

    def forbidden(*args, **kwargs):
        raise AssertionError("incompatible stores must be rejected before inventory scans")

    monkeypatch.setattr(company_query_audit, "LoadCompanySyncConfiguration", forbidden)
    report = AuditCompanyDatabase(collection, facts_path=formal, now=fixtures.NOW,
        budget_seconds=30, sqlite_policy=SQLitePolicyFixture())
    assert report["status"] == "failed"
    database = report["summary"]["database"]
    assert database["incompatible_stores"] == ["sources", "facts"]
    assert not database["complete"] and not database["budget_exhausted"]
    public = BuildReport("company-resume", (DiagnosticResult("company_resume", 1, 0, report, None),))
    assert public["checks"][0]["summary"]["database"]["incompatible_stores"] == ["sources", "facts"]
    assert (collection.read_bytes(), formal.read_bytes()) == before


def test_optional_journal_is_read_only_and_rejected_when_incompatible(tmp_path):
    index = fixtures.BuildCompanyEvidence(tmp_path)
    journal = tmp_path / "company_sync.sqlite3"
    for present in (False, True):
        if present:
            with SQLiteSession(journal) as connection:
                connection.run("CREATE TABLE obsolete(value TEXT)")
            original = journal.read_bytes()
        report = AuditCompanyDatabase(
            index.path,
            facts_path=index.facts_path,
            now=fixtures.NOW,
            budget_seconds=10,
            sqlite_policy=SQLitePolicyFixture(),
        )
        result = DiagnosticResult("company_resume", int(present), 0, report, None)
        public = BuildReport("company-resume", (result,))
        database = public["checks"][0]["summary"]["database"]
        if present:
            assert report["status"] == "failed" and database["incompatible_stores"] == ["sync"]
            assert journal.read_bytes() == original
        else:
            assert report["status"] == "degraded" and not database["request_history"]["available"]
            assert not journal.exists()


def test_focused_failure_audit_avoids_field_replay_and_never_requests_a_directory(tmp_path, monkeypatch):
    from scripts.download.company import company_query_audit

    def forbidden(*args, **kwargs):
        raise AssertionError("unrelated field audit was invoked")

    index = fixtures.BuildCompanyEvidence(tmp_path)
    monkeypatch.setattr(company_query_audit, "AuditCompanyPublication", forbidden)
    options = ParseOptions(BuildParser("company-resume").parse_args([
        "--company-failure-audit", "--company-collection-database", str(index.path),
        "--company-evidence-database", str(index.facts_path),
    ]))
    command, = BuildCommands(options)
    assert "--failures-only" in command.argv and "--directory" not in command.argv
    report = AuditCompanyDatabase(
        index.path,
        facts_path=index.facts_path,
        now=fixtures.NOW,
        budget_seconds=10,
        sqlite_policy=SQLitePolicyFixture(),
        failures_only=True,
    )
    assert report["status"] == "degraded"
    assert "company_request_history_unavailable" in report["findings"]
    assert "company_failure_files_unavailable" in report["findings"]
    database = report["summary"]["database"]
    assert database["scope"] == "failure_history" and database["read_only"]
    assert not database["failure_objects"]["file_inventory_available"]
    assert database["failure_objects"]["recovered_bodies"] is None
    assert database["failure_objects"]["file_events"] is None
    assert "publication" not in database
