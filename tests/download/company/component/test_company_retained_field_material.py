"""Retained citations restore original inputs for the ordinary field publisher."""

from dataclasses import replace

import pytest

from tests.helpers.download.company.field_material import (
    MATERIAL_TIME,
    MATERIAL_TEXT,
    ReadFieldDependencies,
    PublishFieldMaterial,
    RegisterFieldMaterial,
)
from tests.helpers.download.company.announcement_material import (
    CommitAnnouncement,
    REPURCHASE_PLAN,
    REPURCHASE_PROGRESS,
)
from tests.helpers.download.company.sync_scope import SYNC_SCOPE
from tests.helpers.download.company.sync_runtime import BuildCompanyRuntime
from trader.download.application.company_financial_producer import BuildCompanyFinancialRoundQuery
from trader.download.domain.company_sync import CompanySyncRoundScope
from trader.infra.sqlite_connection import SQLiteSession


@pytest.mark.parametrize("already_rechecked", (False, True))
def test_retained_field_recovery_respects_closed_ranges_and_revisions_then_reproves_exact_original(tmp_path, already_rechecked):
    runtime, reader, _, physical = BuildCompanyRuntime(tmp_path)
    runtime.initialize(SYNC_SCOPE.codes, SYNC_SCOPE.cutoff)
    runtime.material.set_population(SYNC_SCOPE.codes)
    plan = CommitAnnouncement(runtime, REPURCHASE_PLAN, key="plan", title="关于回购股份的公告", days=2)
    progress = CommitAnnouncement(runtime, REPURCHASE_PROGRESS, key="progress", title="关于回购股份进展的公告")

    def publish_fields():
        runtime.prepare_local(
            SYNC_SCOPE,
            check=lambda: None,
            cancel_requested=lambda: False,
            eligible_codes=SYNC_SCOPE.codes,
            financial_query=BuildCompanyFinancialRoundQuery(SYNC_SCOPE.cutoff),
        )
        return {item.field: item.state for item in reader.read_fields(SYNC_SCOPE.codes).results}

    assert publish_fields() == {"actual_pct": "verified", "repurchase_purpose": "verified"}
    retained = tmp_path / "retained.sqlite3"
    runtime.material.path.rename(retained)
    runtime.initialize(SYNC_SCOPE.codes, SYNC_SCOPE.cutoff)
    runtime.material.set_population(SYNC_SCOPE.codes)
    if already_rechecked:
        assert publish_fields() == {"actual_pct": "present_unverified", "repurchase_purpose": "present_unverified"}
    source = runtime.material.path
    runtime.material.register_disclosures((replace(progress, digest="f" * 64),))
    with SQLiteSession(source) as connection:
        day = plan.published_at.date().isoformat()
        connection.run("INSERT INTO coverage VALUES('sse',?,?,?)", (day, day, SYNC_SCOPE.cutoff.isoformat()))
    assert runtime.material.recover_published_field_material(retained, SYNC_SCOPE, check=lambda: None) == 0
    assert not runtime.inputs.pending_recovered(SYNC_SCOPE.identity)
    with SQLiteSession(source) as connection:
        connection.run("DELETE FROM coverage")
    assert runtime.material.recover_published_field_material(retained, SYNC_SCOPE, check=lambda: None) == 1
    assert runtime.material.recover_published_field_material(retained, SYNC_SCOPE, check=lambda: None) == 0
    queued, = runtime.inputs.pending_recovered(SYNC_SCOPE.identity)
    assert (queued.code, queued.source_key, queued.record_hash) == (plan.codes[0], plan.identity, plan.digest)
    with SQLiteSession(source) as connection:
        row = connection.run("SELECT record_hash,body_hash FROM disclosures WHERE source_key='progress'").require_one()
        assert tuple(row) == ("f" * 64, None)
    assert publish_fields() == {"actual_pct": "present_unverified", "repurchase_purpose": "verified"}
    assert not runtime.inputs.pending_recovered(SYNC_SCOPE.identity)
    assert not physical


def test_required_pdf_body_and_field_reproof_registration_commit_together(tmp_path):
    material, _, document, _ = PublishFieldMaterial(tmp_path)
    item = document.disclosure
    scope = CompanySyncRoundScope(item.codes, MATERIAL_TIME)
    material.set_population(scope.codes)
    RegisterFieldMaterial(material)
    dependency, = ReadFieldDependencies(material)
    with SQLiteSession(material.path) as collected:
        payload_hash = collected.run("SELECT payload_hash FROM document_extractions").require_one()[0]
        collected.run("UPDATE disclosures SET body_retained=0")
        collected.run("""CREATE TRIGGER interrupt_reproof BEFORE INSERT ON company_recovered_input
            BEGIN SELECT RAISE(ABORT, 'interrupted_before_reproof'); END""")
    with pytest.raises(RuntimeError, match="company_evidence_persistence_unavailable") as failure:
        material.accept_required_document(scope, item, dependency.body_hash, payload_hash, text=MATERIAL_TEXT)
    assert str(failure.value.__cause__) == "interrupted_before_reproof"
    with SQLiteSession(material.path) as collected:
        assert collected.run("SELECT body_retained FROM disclosures").require_one()[0] == 0
        assert collected.run("SELECT COUNT(*) FROM company_recovered_input").require_one()[0] == 0
        collected.run("DROP TRIGGER interrupt_reproof")
    assert not material.accept_required_document(scope, item, dependency.body_hash, payload_hash)
    assert not material.accept_required_document(scope, item, dependency.body_hash, b"x" * 32, text=MATERIAL_TEXT)
    assert material.accept_required_document(scope, item, dependency.body_hash, payload_hash, text=MATERIAL_TEXT)
    with SQLiteSession(material.path) as collected:
        assert collected.run("SELECT body_retained FROM disclosures").require_one()[0] == 1
        queued = collected.run("SELECT scope,code,source_key,record_hash,body_hash,prepared FROM company_recovered_input").require_one()
        assert tuple(queued) == (scope.identity, item.codes[0], item.identity, item.digest, dependency.body_hash, 0)
        collected.run("UPDATE company_recovered_input SET prepared=1")
    assert material.accept_required_document(scope, item, dependency.body_hash, payload_hash)
    with SQLiteSession(material.path) as collected:
        assert collected.run("SELECT prepared FROM company_recovered_input").require_one()[0] == 1
    assert not material.recover_required_text(item.identity, MATERIAL_TEXT, MATERIAL_TIME)
    with pytest.raises(ValueError, match="company_material_recovery_identity_mismatch"):
        material.recover_required_text(item.identity, "different text", MATERIAL_TIME)
