"""Required announcement text and its field reproof are committed together."""

import pytest

from tests.helpers.download.company.field_material import (
    MATERIAL_TIME,
    MATERIAL_TEXT,
    ReadFieldDependencies,
    PublishFieldMaterial,
    RegisterFieldMaterial,
)
from trader.download.domain.company_sync import CompanySyncRoundScope
from trader.infra.sqlite_connection import SQLiteSession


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
