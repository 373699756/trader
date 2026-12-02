"""Retained citations restore original inputs for the ordinary field publisher."""

from dataclasses import replace

import pytest

from tests.download.component.company.test_company_field_material_retention import _AT, _BODY, _dependencies, _legacy, _register
from tests.download.component.company.test_company_new_announcements import _material, _PLAN, _PROGRESS
from tests.download.component.company.test_company_sync_round import _SCOPE
from tests.download.component.company.test_company_sync_runtime import _runtime
from trader.download.application.company_financial_producer import BuildCompanyFinancialRoundQuery
from trader.download.domain.company_sync import CompanySyncRoundScope
from trader.infra.sqlite_connection import SqliteSession


@pytest.mark.parametrize("already_rechecked", (False, True))
def test_retained_field_recovery_respects_closed_ranges_and_revisions_then_reproves_exact_original(tmp_path, already_rechecked):
    runtime, reader, _, physical = _runtime(tmp_path)
    runtime.initialize(_SCOPE.codes, _SCOPE.cutoff)
    runtime.material.set_population(_SCOPE.codes)
    plan = _material(runtime, _PLAN, key="plan", title="关于回购股份的公告", days=2)
    progress = _material(runtime, _PROGRESS, key="progress", title="关于回购股份进展的公告")

    def publish_fields():
        runtime.prepare_local(
            _SCOPE,
            check=lambda: None,
            cancel_requested=lambda: False,
            eligible_codes=_SCOPE.codes,
            financial_query=BuildCompanyFinancialRoundQuery(_SCOPE.cutoff),
        )
        return {item.field: item.state for item in reader.read_fields(_SCOPE.codes).results}

    assert publish_fields() == {"actual_pct": "verified", "repurchase_purpose": "verified"}
    retained = tmp_path / "retained.sqlite3"
    runtime.material.path.rename(retained)
    runtime.initialize(_SCOPE.codes, _SCOPE.cutoff)
    runtime.material.set_population(_SCOPE.codes)
    if already_rechecked:
        assert publish_fields() == {"actual_pct": "present_unverified", "repurchase_purpose": "present_unverified"}
    source = runtime.material.path
    runtime.material.register_disclosures((replace(progress, digest="f" * 64),))
    with SqliteSession(source) as connection:
        day = plan.published_at.date().isoformat()
        connection.run("INSERT INTO coverage VALUES('sse',?,?,?)", (day, day, _SCOPE.cutoff.isoformat()))
    assert runtime.material.recover_published_field_material(retained, _SCOPE, check=lambda: None) == 0
    assert not runtime.inputs.pending_recovered(_SCOPE.identity)
    with SqliteSession(source) as connection:
        connection.run("DELETE FROM coverage")
    assert runtime.material.recover_published_field_material(retained, _SCOPE, check=lambda: None) == 1
    assert runtime.material.recover_published_field_material(retained, _SCOPE, check=lambda: None) == 0
    queued, = runtime.inputs.pending_recovered(_SCOPE.identity)
    assert (queued.code, queued.source_key, queued.record_hash) == (plan.codes[0], plan.identity, plan.digest)
    with SqliteSession(source) as connection:
        row = connection.run("SELECT record_hash,body_hash FROM disclosures WHERE source_key='progress'").require_one()
        assert tuple(row) == ("f" * 64, None)
    assert publish_fields() == {"actual_pct": "present_unverified", "repurchase_purpose": "verified"}
    assert not runtime.inputs.pending_recovered(_SCOPE.identity)
    assert not physical


def test_required_pdf_body_and_field_reproof_registration_commit_together(tmp_path):
    material, _, document, _ = _legacy(tmp_path)
    item = document.disclosure
    scope = CompanySyncRoundScope(item.codes, _AT)
    material.set_population(scope.codes)
    _register(material)
    dependency, = _dependencies(material)
    with SqliteSession(material.path) as collected:
        payload_hash = collected.run("SELECT payload_hash FROM document_extractions").require_one()[0]
        collected.run("UPDATE disclosures SET body_retained=0")
        collected.run("""CREATE TRIGGER interrupt_reproof BEFORE INSERT ON company_recovered_input
            BEGIN SELECT RAISE(ABORT, 'interrupted_before_reproof'); END""")
    with pytest.raises(RuntimeError, match="company_evidence_persistence_unavailable") as failure:
        material.accept_required_document(scope, item, dependency.body_hash, payload_hash, text=_BODY)
    assert str(failure.value.__cause__) == "interrupted_before_reproof"
    with SqliteSession(material.path) as collected:
        assert collected.run("SELECT body_retained FROM disclosures").require_one()[0] == 0
        assert collected.run("SELECT COUNT(*) FROM company_recovered_input").require_one()[0] == 0
        collected.run("DROP TRIGGER interrupt_reproof")
    assert not material.accept_required_document(scope, item, dependency.body_hash, payload_hash)
    assert not material.accept_required_document(scope, item, dependency.body_hash, b"x" * 32, text=_BODY)
    assert material.accept_required_document(scope, item, dependency.body_hash, payload_hash, text=_BODY)
    with SqliteSession(material.path) as collected:
        assert collected.run("SELECT body_retained FROM disclosures").require_one()[0] == 1
        queued = collected.run("SELECT scope,code,source_key,record_hash,body_hash,prepared FROM company_recovered_input").require_one()
        assert tuple(queued) == (scope.identity, item.codes[0], item.identity, item.digest, dependency.body_hash, 0)
        collected.run("UPDATE company_recovered_input SET prepared=1")
    assert material.accept_required_document(scope, item, dependency.body_hash, payload_hash)
    with SqliteSession(material.path) as collected:
        assert collected.run("SELECT prepared FROM company_recovered_input").require_one()[0] == 1
    assert not material.recover_required_text(item.identity, _BODY, _AT)
    with pytest.raises(ValueError, match="company_material_recovery_identity_mismatch"):
        material.recover_required_text(item.identity, "different text", _AT)
