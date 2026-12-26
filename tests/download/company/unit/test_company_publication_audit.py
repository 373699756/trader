"""Publication coverage and receipt diagnostics must not turn missing evidence into success."""

from datetime import timedelta
import json
import sqlite3

from scripts.core.contracts import DiagnosticResult
from scripts.core.projections import BuildReport
from tests.helpers.download.configuration import CompanyEventPolicyFixture
from tests.helpers.shared.configuration import SQLitePolicyFixture

import time

import pytest

from scripts.download.company.company_publication_audit import AuditCompanyPublication
from scripts.download.company.company_query_audit import AuditCompanyDatabase
from tests.helpers.download.company import company_evidence as fixtures
from trader.download.domain.company_evidence import DisclosurePage
from trader.download.infra.company_raw_files import CompanyRawFiles
from trader.download.infra.company_sync_journal import COMPANY_SYNC_JOURNAL_SCHEMA
from trader.infra.sqlite_connection import EnsureSQLiteSchema, SQLiteSession, SQLiteTransaction




def _audit(index, now=fixtures.NOW):
    return AuditCompanyPublication(index.path, index.facts_path, now=now, deadline=time.monotonic() + 10, sqlite_policy=SQLitePolicyFixture())






















def test_field_indexes_leave_both_files_read_only_and_consumer_on_original_tables(tmp_path, monkeypatch):
    from scripts.download.company import company_publication_audit
    from tests.helpers.download.company.company_annual_income import PublishAnnualContract

    index = fixtures.BuildCompanyEvidence(tmp_path)
    PublishAnnualContract(index)
    fields = company_publication_audit.AuditCompanyFields
    consumer = company_publication_audit._consumer_read
    checked = []

    def check_files(formal, path, *, raw, observed_at):
        for connection, table in ((formal, "company_input_receipt"), (raw, "disclosures")):
            with pytest.raises(sqlite3.OperationalError, match="readonly"):
                connection.run(f"DELETE FROM main.{table} WHERE 0")
            for left, right in (("temp", "main"), ("main", "temp")):
                assert connection.run(
                    f"SELECT * FROM {left}.{table} EXCEPT SELECT * FROM {right}.{table}"
                ).fetchone() is None
        checked.append("files")
        return fields(formal, path, raw=raw, observed_at=observed_at)

    def check_consumer(formal, *args):
        assert formal.run("SELECT name FROM sqlite_temp_master WHERE name='company_input_receipt'").fetchone() is None
        checked.append("consumer")
        return consumer(formal, *args)

    monkeypatch.setattr(company_publication_audit, "AuditCompanyFields", check_files)
    monkeypatch.setattr(company_publication_audit, "_consumer_read", check_consumer)
    result = AuditCompanyPublication(
        index.path, index.facts_path, now=fixtures.NOW, deadline=time.monotonic() + 30,
        sqlite_policy=SQLitePolicyFixture(), event_policy=CompanyEventPolicyFixture(),
    )
    assert checked == ["files", "consumer"] and result["consumer_read"]["consistent"]


def test_inventory_distinguishes_unreproved_rules_from_an_unreadable_database(tmp_path, monkeypatch):
    from tests.helpers.download.company.company_annual_income import PublishAnnualContract
    from trader.download.infra import company_facts_reader

    index = fixtures.BuildCompanyEvidence(tmp_path)
    PublishAnnualContract(index)
    monkeypatch.setattr(company_facts_reader, "CompanyFieldProofRulesHash", lambda: b"x" * 32)
    result = AuditCompanyPublication(
        index.path, index.facts_path, now=fixtures.NOW, deadline=time.monotonic() + 30,
        sqlite_policy=SQLitePolicyFixture(), event_policy=CompanyEventPolicyFixture(),
    )
    assert result["consumer_read"]["failure"] == "company_field_rules_unreproved"
    assert not result["consumer_read"]["checked"]
    assert "company_consumer_read_not_verified" in result["findings"]


def test_report_reuse_requires_same_values_and_stays_within_one_audit(tmp_path, monkeypatch):
    from scripts.download.company import company_field_audit
    from tests.helpers.download.company.company_annual_income import PublishAnnualContract

    index = fixtures.BuildCompanyEvidence(tmp_path)
    PublishAnnualContract(index)
    read = company_field_audit.ReadCompanyFinancialIssuerEvidence
    observed = []

    def record(raw, formal, report, observed_at, extraction_hash):
        observed.append(report.book_value_per_share)
        return read(raw, formal, report, observed_at, extraction_hash)

    monkeypatch.setattr(company_field_audit, "ReadCompanyFinancialIssuerEvidence", record)
    _audit(index)
    assert observed == [1.0]
    with SQLiteSession(index.facts_path) as formal:
        formal.run("UPDATE company_latest_financial SET bps=2 WHERE code='600001'")
    _audit(index)
    assert observed == [1.0, 1.0, 2.0]


def test_known_population_without_formal_publication_cannot_pass(tmp_path):
    index = fixtures.BuildCompanyEvidence(tmp_path)
    result = AuditCompanyDatabase(index.path, facts_path=index.facts_path, now=fixtures.NOW, budget_seconds=10, sqlite_policy=SQLitePolicyFixture())
    assert result["status"] == "degraded"
    assert "company_publication_missing" in result["findings"]
    assert "company_population_unpublished" in result["findings"]
    assert not result["summary"]["database"]["request_history"]["available"]


def test_public_inventory_keeps_failed_verification_reasons_without_private_details():
    reasons = [
        "company_financial_source_identity_unconfirmed", "company_latest_financial_fields_missing",
        "company_consumer_read_not_verified", "company_failure_inventory_incomplete",
        "company_failure_audit_concurrent_change",
    ]
    publication = {"findings": [*reasons, "private_detail"]}
    report = {"status": "degraded", "summary": {"database": {"publication": publication}}}
    public = BuildReport("company-resume", (DiagnosticResult("company_resume", 0, 0, report, None),))
    assert public["checks"][0]["summary"]["database"]["publication"]["findings"] == reasons
    assert "private_detail" not in json.dumps(public)


def test_recovery_audit_separates_requests_retained_attempts_and_exact_receipts(tmp_path):
    index = fixtures.BuildCompanyEvidence(tmp_path)
    item = fixtures.DisclosureFixture("first", digest="a" * 64)
    older = fixtures.DisclosureFixture("first", digest="b" * 64)
    raw = CompanyRawFiles(
        tmp_path / "raw",
        capacity=1_000_000,
        analysis_reserve=10_000,
        free_reserve=10_000,
        maximum_document_bytes=10_000,
    )
    for minutes, document in ((10, older), (8, item), (3, item)):
        attempted = fixtures.NOW - timedelta(minutes=minutes)
        raw.retain_failure(document, "timeout", "private_policy", attempted.isoformat())
    index.register_disclosures((item,))
    assert index.commit_document(item, fixtures.DocumentExtraction("公告正文"), fixtures.NOW)
    index.publish(item.codes, fixtures.NOW)
    journal = tmp_path / "company_sync.sqlite3"
    with SQLiteSession(journal) as connection:
        EnsureSQLiteSchema(connection, COMPANY_SYNC_JOURNAL_SCHEMA, allow_create=True, exact=True)
        connection.run_many(
            "INSERT INTO company_sync_request VALUES(?, 'round', 'announcements', ?, ?, 'example.test', 'GET', ?, ?, ?)",
            (
                (1, 1, "a", 1, 200, "timeout"),
                (2, 1, "a", 1, 206, ""),
                (3, 2, "a", 1, None, "connection_failed"),
                (4, 3, "a", 1, 200, ""),
                (5, 4, "b", 0, None, "unobserved_document_replaced"),
                (6, 5, "b", 0, None, ""),
                (7, 6, "c", 1, 200, "timeout"),
            ),
        )
    before = (index.path.read_bytes(), index.facts_path.read_bytes(), journal.read_bytes())
    report = AuditCompanyDatabase(
        index.path,
        facts_path=index.facts_path,
        now=fixtures.NOW,
        budget_seconds=10,
        sqlite_policy=SQLitePolicyFixture(),
    )
    public = BuildReport("company-resume", (DiagnosticResult("company_resume", 0, 0, report, None),))
    database = public["checks"][0]["summary"]["database"]
    assert database["request_history"] == {
        "available": True, "attempts": 7, "failed_attempts": 3, "later_success": 2, "same_step_success": 1,
        "unconfirmed": 1, "unobserved_replaced": 1, "failures": {"timeout": 2, "connection_failed": 1},
        "step_failures": {},
    }
    failures = database["failure_objects"]
    assert failures["events"] == database["failure_history"]["total"] == 0
    assert failures["file_events"] == 3 and failures["file_objects"] == 2
    assert failures["states"] == {"published": 1, "revision_changed": 1}
    assert failures["recovered_bodies"] == failures["unconfirmed_bodies"] == 1
    assert failures["pending_bodies"] == 0
    assert [row["recovery_seconds"] for row in failures["objects"]] == [180, None]
    assert "private_policy" not in json.dumps(public)
    focused = AuditCompanyDatabase(
        index.path,
        facts_path=index.facts_path,
        now=fixtures.NOW,
        budget_seconds=10,
        sqlite_policy=SQLitePolicyFixture(),
        failures_only=True,
    )
    assert focused["status"] == "degraded"
    assert "company_failed_requests_without_later_success" in focused["findings"]
    public = BuildReport("company-resume", (DiagnosticResult("company_resume", 0, 0, focused, None),))
    assert "company_failed_requests_without_later_success" in {item["code"] for item in public["findings"]}
    assert "publication" not in public["checks"][0]["summary"]["database"]
    assert before == (index.path.read_bytes(), index.facts_path.read_bytes(), journal.read_bytes())


def test_malformed_failure_file_marks_the_inventory_incomplete_without_exposing_contents(tmp_path):
    index = fixtures.BuildCompanyEvidence(tmp_path)
    root = tmp_path / "raw" / "failed"
    root.mkdir(parents=True)
    (root / "failure-invalid.json").write_text("private_data", encoding="utf-8")
    report = AuditCompanyDatabase(
        index.path,
        facts_path=index.facts_path,
        now=fixtures.NOW,
        budget_seconds=10,
        sqlite_policy=SQLitePolicyFixture(),
    )
    assert "company_failure_inventory_incomplete" in report["findings"]
    failures = report["summary"]["database"]["failure_objects"]
    assert failures["invalid_files"] == 1 and failures["recovered_bodies"] is None
    assert "private_data" not in json.dumps(report)






@pytest.mark.parametrize("diagnostic", [
    "stage=download;record=first;version=a", "object_id=first", "object_id=first > revision=a > revision=b",
    "object_id=first > revision=a > object_id=second", "object_id=first > revision=a/b",
])
def test_failure_identity_rejects_retired_or_ambiguous_diagnostics(diagnostic):
    from scripts.download.company.company_failure_audit import ParseCompanyFailureIdentity

    assert ParseCompanyFailureIdentity(diagnostic) is None














def test_local_material_inspection_verifies_text_and_compares_formal_contract_without_writes(tmp_path):
    from scripts.download.company.company_field_audit import InspectCompanyFieldMaterial
    from tests.helpers.download.company.company_annual_income import PublishAnnualContract

    index = fixtures.BuildCompanyEvidence(tmp_path, text_root=tmp_path / "raw" / "text")
    PublishAnnualContract(index)
    before = (index.path.read_bytes(), index.facts_path.read_bytes())
    report = InspectCompanyFieldMaterial(index.path, index.facts_path, ("contract-income",), sqlite_policy=SQLitePolicyFixture(),
                                        observed_at=fixtures.NOW, event_policy=CompanyEventPolicyFixture())
    assert report["stable_read"] and report["read_only"] and not report["field_correctness_verified"]
    item = report["items"][0]
    assert item["material_available"] and item["current_receipt"]
    assert len(item["body_hash"]) == 64 and len(item["excerpts"]) <= 16
    assert all(len(excerpt["text"]) <= 150 for excerpt in item["excerpts"])
    assert item["contracts"][0]["contract_amount"] == 200_000_000
    assert item["contracts"][0]["annual_revenue"] is None
    assert item["reparsed_contract"]["binding_confirmed"]
    assert item["reparsed_contract"]["contract_amount"] == 200_000_000
    assert item["reparsed_contract"]["annual_revenue"] is None and item["reparsed_contract"]["published"] is False
    pending = {field["field"]: field for field in item["unverified_fields"]}
    assert set(pending) == {"annual_revenue", "revenue_disclosed_at", "contract_revenue_pct", "amount_basis"}
    assert all(field["code"] == "600001" and field["state"] == "verification_required" for field in pending.values())
    assert all(field["evidence"] == [] for field in pending.values())
    assert all(field["code"] == "600001" for field in item["field_conclusions"])
    assert not item["unverified_fields_truncated"]
    assert (index.path.read_bytes(), index.facts_path.read_bytes()) == before


@pytest.mark.parametrize("keys", ((), ("x",) * 7, ("duplicate", "duplicate")))
def test_material_inspection_rejects_unbounded_or_duplicate_keys_before_io(tmp_path, keys):
    from scripts.download.company.company_field_audit import InspectCompanyFieldMaterial

    with pytest.raises(ValueError, match="company_material_keys_invalid"):
        InspectCompanyFieldMaterial(tmp_path / "missing.sqlite3", tmp_path / "missing-facts.sqlite3", keys, sqlite_policy=SQLitePolicyFixture(),
                                    observed_at=fixtures.NOW, event_policy=CompanyEventPolicyFixture())
    assert not tuple(tmp_path.iterdir())


def test_material_pending_fields_remain_visible_without_text_and_exclude_other_events(tmp_path, monkeypatch):
    from scripts.download.company import company_field_audit
    from tests.helpers.download.company.company_annual_income import PublishAnnualContract
    from trader.download.domain.company_evidence import DisclosurePartition

    index = fixtures.BuildCompanyEvidence(tmp_path, text_root=tmp_path / "raw" / "text")
    PublishAnnualContract(index)
    other = fixtures.DisclosureFixture("another-contract", "关于签订重大合同的公告")
    index.commit_page(DisclosurePartition("sse", other.published_at.date(), other.published_at.date()),
                      DisclosurePage((other,), 1, False), fixtures.NOW)
    index.commit_document(other, fixtures.DocumentExtraction(
        "本公司已签订正式合同。合同金额人民币1亿元。相关年度收入和税收口径尚待核实。"
    ), fixtures.NOW)
    index.publish(other.codes, fixtures.NOW)
    before = (index.path.read_bytes(), index.facts_path.read_bytes())
    def missing_text(_self, _digest):
        raise FileNotFoundError("isolated unavailable source")
    monkeypatch.setattr(company_field_audit.CompanyDocumentFiles, "read", missing_text)

    report = company_field_audit.InspectCompanyFieldMaterial(
        index.path, index.facts_path, ("contract-income",), sqlite_policy=SQLitePolicyFixture(),
        observed_at=fixtures.NOW, event_policy=CompanyEventPolicyFixture(),
    )

    item, = report["items"]
    assert item["material_available"] is False and item["material_failure"] == "FileNotFoundError"
    assert item["current_receipt"] and "reparsed_contract" not in item
    assert len(item["unverified_fields"]) == 4
    assert {field["event_id"] for field in item["unverified_fields"]} == {"contract-income:operating_contract"}
    assert all(field["state"] == "verification_required" and field["evidence"] == [] for field in item["unverified_fields"])
    assert not report["field_correctness_verified"] and (index.path.read_bytes(), index.facts_path.read_bytes()) == before


def test_material_inspection_does_not_count_a_previous_extraction_receipt_as_current(tmp_path):
    from scripts.download.company.company_field_audit import InspectCompanyFieldMaterial
    from tests.helpers.download.company.company_annual_income import PublishAnnualContract

    index = fixtures.BuildCompanyEvidence(tmp_path, text_root=tmp_path / "raw" / "text")
    PublishAnnualContract(index)
    with SQLiteSession(index.facts_path) as formal, SQLiteTransaction(formal, immediate=True):
        formal.run("UPDATE company_input_receipt SET extraction_hash=? WHERE outcome='valid'", (b"x" * 32,))
    before = (index.path.read_bytes(), index.facts_path.read_bytes())
    report = InspectCompanyFieldMaterial(index.path, index.facts_path, ("contract-income",), sqlite_policy=SQLitePolicyFixture(),
                                        observed_at=fixtures.NOW, event_policy=CompanyEventPolicyFixture())
    assert report["stable_read"] and report["items"][0]["material_available"]
    assert report["items"][0]["current_receipt"] is False
    assert (index.path.read_bytes(), index.facts_path.read_bytes()) == before
