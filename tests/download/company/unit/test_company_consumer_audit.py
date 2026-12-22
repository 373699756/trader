"""Formal reader consistency is independent of source quality and repair planning."""

import json
import sqlite3
import time
from dataclasses import replace
from datetime import timedelta

import pytest

from tests.helpers.download.configuration import CompanyEventPolicyFixture
from scripts.core.contracts import DiagnosticResult
from scripts.core.projections import BuildReport
from scripts.download.company import company_publication_audit as audit
from scripts.download.company import company_resume
from tests.helpers.download.company import company_evidence as fixtures
from tests.helpers.shared.configuration import SQLitePolicyFixture
from tests.helpers.shared.tool_cli import BuildToolCommands, ParseBusinessOptions, ParseToolArguments
from trader.download.domain.company_document_links import CompanyPublishedEvidenceLink
from trader.download.domain.company_events import CompanyDataState, CompanyEvidenceLink
from trader.download.domain.company_normalization import CompanyNormalizationCommit
from trader.download.infra.company_facts_index import CompanyInputReceipt
from trader.infra.sqlite_connection import SQLiteSession


def _index(tmp_path):
    index = fixtures.BuildCompanyEvidence(tmp_path)
    index.publish(("600001",), fixtures.NOW)
    return index


def _audit(index):
    return audit.AuditCompanyConsumer(
        index.facts_path, now=fixtures.NOW, budget_seconds=30,
        sqlite_policy=SQLitePolicyFixture(), event_policy=CompanyEventPolicyFixture(),
    )


@pytest.fixture
def adopted_index(tmp_path, monkeypatch):
    index = fixtures.BuildCompanyEvidence(tmp_path)
    original = fixtures.NOW - timedelta(minutes=2)
    adopted = fixtures.NOW - timedelta(minutes=1)
    index.publish(("600001",), original)
    with SQLiteSession(index.facts_path) as formal:
        parent = audit.ReadCompanyPublicationIdentity(formal)
        fact, = audit.ReadCompanyFactRows(formal, ("600001",))
    end = original.date() + timedelta(days=180)
    fact = replace(fact, unlock_checked_at=original, unlock_coverage_end=end, unlock_state=CompanyDataState.COMPLETE)
    signature = b"p" * 32
    proof = CompanyInputReceipt(
        "cninfo", "unlock", fact.code, "1" * 64, signature, b"b" * 32, original,
        "field_attempted", f"unlock_window:{end}:{signature.hex()}",
    )
    monkeypatch.setattr(index._facts, "_adoption_clock", lambda: adopted)
    publication = index._facts.publish(
        (fact,), {}, parent, original, receipts=(proof,), normalization=CompanyNormalizationCommit("9" * 64, b"g" * 32),
    )
    return index, fact, publication.identity


@pytest.mark.parametrize("later_fact", (False, True))
def test_consumer_audit_uses_later_of_fact_and_confirmed_adoption(adopted_index, later_fact):
    index, fact, adoption = adopted_index
    assert fact.published_at < adoption.published_at < fixtures.NOW
    if later_fact:
        fact = replace(fact, published_at=fixtures.NOW)
        index._facts.publish((fact,), {}, adoption, fixtures.NOW)
    reader = audit.SQLiteCompanyEvidenceReader(
        index.facts_path, event_policy=CompanyEventPolicyFixture(), sqlite_policy=SQLitePolicyFixture(),
    )
    assert reader.read((fact.code,)) == (replace(fact, published_at=max(fact.published_at, adoption.published_at)),)
    report = _audit(index)
    assert report["status"] == "passed" and report["summary"]["consumer_audit"]["consumer_read"]["facts_equal"]


def test_publication_audit_accepts_adoption_but_still_reports_incomplete_components(adopted_index):
    index, _, _ = adopted_index
    result = audit.AuditCompanyPublication(
        index.path, index.facts_path, now=fixtures.NOW, deadline=time.monotonic() + 30,
        sqlite_policy=SQLitePolicyFixture(), event_policy=CompanyEventPolicyFixture(),
    )
    assert result["consumer_read"]["consistent"] and "company_consumer_read_not_verified" not in result["findings"]
    assert "company_components_incomplete" in result["findings"]


def test_consumer_audit_rejects_reader_returning_unprojected_fact(adopted_index, monkeypatch):
    index, fact, _ = adopted_index
    monkeypatch.setattr(audit.SQLiteCompanyEvidenceReader, "visit",
                        lambda reader, codes, consume, **kwargs: consume(fact))
    report = _audit(index)
    consumer = report["summary"]["consumer_audit"]["consumer_read"]
    assert report["status"] == "degraded" and not consumer["facts_equal"] and not consumer["consistent"]


@pytest.mark.parametrize("change", (
    "DELETE FROM company_normalization_commit",
    "DELETE FROM company_input_receipt WHERE policy_id GLOB 'formal_risk_adoption:*'",
    "UPDATE company_input_receipt SET published_at=published_at-1 WHERE policy_id GLOB 'formal_risk_adoption:*'",
), ids=("missing-commit", "missing-receipt", "backdated-receipt"))
def test_consumer_audit_rejects_invalid_adoption_confirmation(adopted_index, change):
    index, _, _ = adopted_index
    with SQLiteSession(index.facts_path) as formal:
        formal.run(change)
    index._facts.publish_file()
    report = _audit(index)
    assert report["status"] == "degraded" and "company_consumer_read_not_verified" in report["findings"]
    assert report["summary"]["consumer_audit"]["consumer_read"]["failure"] == "company_consumer_unreadable"


def test_formal_consumer_audit_never_plans_repairs_or_checks_source_quality(tmp_path, monkeypatch):
    index = _index(tmp_path)
    before = index.facts_path.read_bytes(), index.path.read_bytes()

    def forbidden(*args, **kwargs):
        raise AssertionError("consumer consistency must not inspect collection recovery")

    monkeypatch.setattr(audit, "AuditCompanyFields", forbidden)
    monkeypatch.setattr(audit, "ReadUnusedCompanyFinancialInputs", forbidden)
    report = _audit(index)
    summary = report["summary"]["consumer_audit"]
    assert report["status"] == "passed" and summary["complete"] and summary["stable_read"]
    assert summary["consumer_read"]["stocks"] == 1 and summary["consumer_read"]["consistent"]
    assert summary["scope"] == "formal_reader_consistency_only"
    assert all(summary[name] is False for name in (
        "collection_checked", "recovery_planned", "field_correctness_verified", "full_market_verified", "http_checked",
    ))
    assert before == (index.facts_path.read_bytes(), index.path.read_bytes())


def test_concurrent_formal_writer_prevents_a_consistency_pass(tmp_path, monkeypatch):
    index = _index(tmp_path)
    visit = audit.SQLiteCompanyEvidenceReader.visit

    def changed(reader, *args, **kwargs):
        result = visit(reader, *args, **kwargs)
        index.publish(("600001",), fixtures.NOW + timedelta(days=1))
        return result

    monkeypatch.setattr(audit.SQLiteCompanyEvidenceReader, "visit", changed)
    report = _audit(index)
    assert report["status"] == "degraded"
    assert not report["summary"]["consumer_audit"]["complete"]
    assert "company_audit_concurrent_change" in report["findings"]


def test_reader_link_mismatch_cannot_pass_fact_and_field_consistency(tmp_path, monkeypatch):
    index = _index(tmp_path)
    read = audit.SQLiteCompanyEvidenceReader.read_document_links

    def different(reader, codes, **kwargs):
        snapshot = read(reader, codes, **kwargs)
        return replace(snapshot, links=(CompanyPublishedEvidenceLink(
            "600001", "cninfo", "a" * 64,
            CompanyEvidenceLink("unexpected", "额外链接", "https://example.test", fixtures.NOW, False),
        ),))

    monkeypatch.setattr(audit.SQLiteCompanyEvidenceReader, "read_document_links", different)
    report = _audit(index)
    consumer = report["summary"]["consumer_audit"]["consumer_read"]
    assert consumer["facts_equal"] and consumer["fields_equal"] and consumer["publication_equal"]
    assert not consumer["document_links_equal"] and not consumer["consistent"]
    assert report["status"] == "degraded"


@pytest.mark.parametrize("known", (True, False))
def test_only_own_reader_cancellation_becomes_a_budget_failure(tmp_path, monkeypatch, known):
    index = _index(tmp_path)
    clock = [0.0]
    monkeypatch.setattr(audit.time, "monotonic", lambda: clock[0])
    error = InterruptedError("company_preload_cancelled" if known else "unrelated_interruption")

    def interrupted(*args, **kwargs):
        clock[0] = 30
        assert kwargs["cancel_requested"]()
        raise error

    monkeypatch.setattr(audit.SQLiteCompanyEvidenceReader, "visit", interrupted)
    if not known:
        with pytest.raises(InterruptedError) as captured:
            _audit(index)
        assert captured.value is error
        return
    report = _audit(index)
    summary = report["summary"]["consumer_audit"]
    assert report["status"] == "failed" and summary["budget_exhausted"]
    assert not summary["complete"] and summary["consumer_read"] == {"checked": False, "http_checked": False}


def test_missing_formal_database_is_not_created(tmp_path):
    missing = tmp_path / "missing.sqlite3"
    with pytest.raises(sqlite3.OperationalError):
        audit.AuditCompanyConsumer(
            missing, now=fixtures.NOW, budget_seconds=30,
            sqlite_policy=SQLitePolicyFixture(), event_policy=CompanyEventPolicyFixture(),
        )
    assert not missing.exists()


def test_end_deadline_does_not_erase_an_already_observed_reader_failure(tmp_path, monkeypatch):
    index = _index(tmp_path)
    clock = [0.0]
    monkeypatch.setattr(audit.time, "monotonic", lambda: clock[0])

    def unreadable(*args, **kwargs):
        clock[0] = 30
        raise OSError("private reader failure")

    monkeypatch.setattr(audit.SQLiteCompanyEvidenceReader, "visit", unreadable)
    report = _audit(index)
    summary = report["summary"]["consumer_audit"]
    assert report["status"] == "failed" and summary["budget_exhausted"]
    assert summary["consumer_read"]["failure"] == "company_consumer_unreadable"
    assert "company_consumer_read_not_verified" in report["findings"]
    assert "private reader failure" not in json.dumps(report)


def test_public_consumer_mode_is_read_only_and_does_not_require_replay(tmp_path):
    arguments = [
        "download", "company", "coverage",
        "--company-consumer-audit", "--company-evidence-database", str(tmp_path / "facts.sqlite3"),
    ]
    options = ParseBusinessOptions(ParseToolArguments(arguments))
    command, = BuildToolCommands(options)
    assert "--consumer-only" in command.argv and "--directory" not in command.argv
    with pytest.raises(SystemExit):
        ParseToolArguments([*arguments, "--company-database-audit"])
    with pytest.raises(ValueError, match="replay directory"):
        ParseBusinessOptions(ParseToolArguments([*arguments, "--company-replay-directory", str(tmp_path / "replay")]))


def test_worker_consumer_mode_does_not_resolve_a_collection_database(tmp_path, monkeypatch, capsys):
    index = _index(tmp_path)
    monkeypatch.setattr("sys.argv", [
        "company_resume", "--consumer-only", "--facts-database", str(index.facts_path), "--budget-seconds", "30",
    ])
    assert company_resume.Main() == 0
    report = json.loads(capsys.readouterr().out)
    assert report["status"] == "passed" and report["summary"]["consumer_audit"]["consumer_read"]["consistent"]


def test_http_modifier_requires_consumer_mode_and_reaches_worker(tmp_path):
    arguments = ["download", "company", "coverage", "--company-consumer-http"]
    with pytest.raises(ValueError, match="requires --company-consumer-audit"):
        ParseBusinessOptions(ParseToolArguments(arguments))
    options = ParseBusinessOptions(ParseToolArguments([
        *arguments, "--company-consumer-audit", "--company-evidence-database", str(tmp_path / "facts.sqlite3"),
        "--company-collection-database", str(tmp_path / "collection.sqlite3"),
    ]))
    command, = BuildToolCommands(options)
    assert "--consumer-only" in command.argv and "--consumer-http" in command.argv


def _http_evidence(summary):
    digest = "a" * 64
    return {
        "scope": "published_company_document_http", "passed": True, "complete": True,
        "expected_publication_hash": summary["publication_hash"], "loaded_identity": summary["publication_hash"],
        "codes": summary["consumer_read"]["stocks"], "verified_links": 1, "http_requests": 6,
        "invalid_queries_rejected": 5, "links_digest": digest,
        **{key: 0 for key in ("handler_file_attempts", "handler_sql_attempts", "handler_network_attempts",
                             "external_network_attempts", "business_write_attempts")},
        "source_unchanged": True, "source_payload_sha256_before": [digest, None, digest],
        "source_payload_sha256_after": [digest, None, digest], "server_stopped": True, "resources_stopped": True,
        "budget_exhausted": False, "failure": None, "source_admission_verified": False,
        "production_enabled": False, "full_sync_verified": False, "performance_accepted": False,
    }


@pytest.mark.parametrize("change", (None, "identity", "io", "links", "shutdown", "quality", "fingerprint"))
def test_http_public_evidence_requires_matching_identity_no_io_and_bounded_shutdown(tmp_path, change):
    report = _audit(_index(tmp_path))
    summary = report["summary"]["consumer_audit"]
    summary.update(scope="formal_reader_and_document_http", http_checked=True)
    summary["consumer_read"]["document_links"] = 1
    http = _http_evidence(summary)
    summary["http_audit"] = http
    http["private_payload"] = "DO_NOT_EXPORT"
    if change == "identity":
        http["loaded_identity"] = "b" * 64
    elif change == "io":
        http["handler_sql_attempts"] = 1
    elif change == "links":
        http["verified_links"] = 0
    elif change == "shutdown":
        http["resources_stopped"] = False
    elif change == "quality":
        http["source_admission_verified"] = True
    elif change == "fingerprint":
        http["source_payload_sha256_after"] = ["b" * 64, None, "a" * 64]
    projected = BuildReport("company-resume", (DiagnosticResult("company_resume", 0, 0.1, report, None),))
    assert projected["status"] == ("passed" if change is None else "failed")
    assert "DO_NOT_EXPORT" not in json.dumps(projected)


@pytest.mark.parametrize("change", ("scope", "quality", "stable", "stocks", "identity", "consistency"))
def test_public_projection_rejects_contradictory_passes_and_hides_extra_data(tmp_path, change):
    report = _audit(_index(tmp_path))
    summary = report["summary"]["consumer_audit"]
    summary["private_payload"] = "DO_NOT_EXPORT"
    reader = summary["consumer_read"]
    reader["private_payload"] = "DO_NOT_EXPORT"
    valid = BuildReport("company-resume", (DiagnosticResult("company_resume", 0, 0.1, report, None),))
    assert valid["status"] == "passed" and "DO_NOT_EXPORT" not in json.dumps(valid)
    if change == "scope":
        summary["scope"] = "whole_company_quality"
    elif change == "quality":
        summary["field_correctness_verified"] = True
    elif change == "stable":
        summary["stable_read"] = False
    elif change == "stocks":
        reader["stocks"] = True
    elif change == "identity":
        summary["publication_hash"] = "wrong"
    else:
        reader["consistent"] = False
    rejected = BuildReport("company-resume", (DiagnosticResult("company_resume", 0, 0.1, report, None),))
    assert rejected["status"] == "failed"
