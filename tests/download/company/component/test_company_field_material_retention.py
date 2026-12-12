"""Unproved published fields pin existing material without reopening downloads."""

from dataclasses import replace
from datetime import timedelta

import pytest

from tests.helpers.download.company.field_material import (
    MATERIAL_TIME,
    MATERIAL_TEXT,
    BuildMaterialIndex,
    PublishFieldMaterial,
    RegisterFieldMaterial,
    ReadFieldDependencies,
)
from tests.helpers.download.company_resources import SQLiteCompanyFactsIndexFixture
from tests.helpers.download.configuration import CompanyEventPolicyFixture
from trader.download.domain.company_event_extraction import ExtractCompanyFieldEvidence
from trader.download.domain.company_evidence import DisclosurePage, DisclosurePartition
from trader.download.infra.company_facts_index import CompanyInputReceipt, ReadCompanyPublicationIdentity
from trader.download.infra.company_field_result_rows import ReadCompanyFieldResults
from trader.infra.sqlite_connection import SqliteSession, SqliteTransaction


def _verify(index, document, *, only=None, event_policy=None, receipts=()):
    writer = SQLiteCompanyFactsIndexFixture(index.facts_path, event_policy=event_policy or CompanyEventPolicyFixture())
    proofs = ExtractCompanyFieldEvidence(document, MATERIAL_TIME, CompanyEventPolicyFixture())
    assert {item.field for item in proofs} == {"actual_pct", "repurchase_purpose"}
    with SqliteSession(index.facts_path) as formal:
        parent = ReadCompanyPublicationIdentity(formal)
        previous = ReadCompanyFieldResults(formal, ("600001",))
    fields = tuple(next((proof for proof in proofs if proof.field == item.field and (only is None or proof.field == only)), item)
                   for item in previous)
    writer.publish((), {}, parent, MATERIAL_TIME + timedelta(minutes=1), field_results=fields, receipts=receipts)
    return writer.extraction_hash








def test_startup_restores_field_protection_before_discarding_an_older_record(tmp_path):
    index, _raw, document, local = PublishFieldMaterial(tmp_path)
    RegisterFieldMaterial(index)
    original = ReadFieldDependencies(index)[0]
    revised = replace(document.disclosure, digest="revised-record")
    partition = DisclosurePartition("sse", revised.published_at.date(), revised.published_at.date())
    index.commit_page(partition, DisclosurePage((revised,), 1, False), MATERIAL_TIME)
    with SqliteSession(index.path) as collected, SqliteTransaction(collected):
        collected.run("DELETE FROM company_material_dependencies")
    restarted, _raw = BuildMaterialIndex(tmp_path)
    required = ReadFieldDependencies(restarted)
    assert len(required) == 1 and required[0].record_hash == original.record_hash
    assert required[0].body_hash == original.body_hash and required[0].extraction_hash == original.extraction_hash
    assert required[0].current_record_hash == revised.digest and not required[0].is_current_version
    assert local.path.is_file() and restarted._documents.read(original.body_hash) == MATERIAL_TEXT




def test_changed_extraction_identity_does_not_release_an_original_field_dependency(tmp_path):
    index, _raw, document, local = PublishFieldMaterial(tmp_path)
    RegisterFieldMaterial(index)
    original = ReadFieldDependencies(index)[0]
    policy = replace(CompanyEventPolicyFixture(), risk_days=367)
    writer = SQLiteCompanyFactsIndexFixture(index.facts_path, event_policy=policy)
    receipt = CompanyInputReceipt(
        document.disclosure.source, document.disclosure.identity, "600001", document.disclosure.digest,
        writer.extraction_hash, original.body_hash, MATERIAL_TIME + timedelta(minutes=1),
    )
    _verify(index, document, event_policy=policy, receipts=(receipt,))
    RegisterFieldMaterial(index, extraction_hash=writer.extraction_hash)
    assert ReadFieldDependencies(index)[0].extraction_hash == original.extraction_hash
    assert local.path.is_file()


@pytest.mark.parametrize("column,value", (("code", "600002"), ("record_hash", "other-record"), ("body_hash", b"x" * 32)))
def test_other_security_or_version_receipt_cannot_create_a_field_material_dependency(tmp_path, column, value):
    index, _raw, _document, _local = PublishFieldMaterial(tmp_path)
    with SqliteSession(index.facts_path) as formal, SqliteTransaction(formal):
        formal.run(f"UPDATE company_input_receipt SET {column}=? WHERE outcome='valid'", (value,))
    RegisterFieldMaterial(index)
    assert ReadFieldDependencies(index) == ()


def test_missing_formal_publication_does_not_pin_unpublished_field_claims(tmp_path):
    index, _raw, _document, _local = PublishFieldMaterial(tmp_path)
    with SqliteSession(index.facts_path) as formal, SqliteTransaction(formal):
        formal.run("DELETE FROM company_publication")
    RegisterFieldMaterial(index)
    assert ReadFieldDependencies(index) == ()






def test_no_event_fields_do_not_create_material_obligations(tmp_path):
    index, _raw = BuildMaterialIndex(tmp_path)
    index.publish(("600001",), MATERIAL_TIME)
    RegisterFieldMaterial(index)
    assert ReadFieldDependencies(index) == ()
