"""Published field evidence and retained source files for recovery tests."""

from __future__ import annotations

import hashlib
from dataclasses import replace
from pathlib import Path

from tests.helpers.download.company import company_evidence as fixtures
from tests.helpers.download.company_resources import (
    CompanyDocumentFilesFixture,
    CompanyResearchFixture,
    SQLiteCompanyEvidenceReaderFixture,
    SQLiteCompanyFactsIndexFixture,
)
from tests.helpers.download.configuration import CompanyEventPolicyFixture
from trader.download.domain.company_event_extraction import ExtractCompanyEvents
from trader.download.domain.company_evidence import CompanyDocument, DisclosurePage, DisclosurePartition
from trader.download.infra.company_fact_rows import ReadCompanyFactRows
from trader.download.infra.company_facts_index import CompanyInputReceipt, ReadCompanyPublicationIdentity
from trader.download.infra.company_field_recovery import (
    CompanyMaterialDependency,
    ReadRequiredCompanyMaterialDependencies,
    RegisterCompanyMaterialDependencies,
)
from trader.download.infra.company_raw_files import CompanyLocalDocument, CompanyRawFiles
from trader.infra.sqlite_connection import SQLiteSession, SQLiteTransaction


MATERIAL_TIME = fixtures.NOW
MATERIAL_TEXT = (
    "证券代码：600001\n本公司首次回购股份100万股，占公司总股本的比例为0.3%。\n"
    "回购股份用于注销。\n公司董事会保证本次披露的信息真实、准确、完整，相关安排请以正式披露的本次回购实施情况为准。"
)


def BuildMaterialIndex(root: Path) -> tuple[CompanyResearchFixture, CompanyRawFiles]:
    raw = CompanyRawFiles(root, capacity=10_000_000, analysis_reserve=1_000_000, free_reserve=1000,
                          maximum_document_bytes=64 * 1024**2)
    index = CompanyResearchFixture(
        root / "company_evidence.sqlite3", facts_path=root / "company_facts.sqlite3",
        documents=CompanyDocumentFilesFixture(root / "text"), raw_files=raw,
    )
    index.initialize()
    return index, raw


def PublishFieldMaterial(root: Path) -> tuple[CompanyResearchFixture, CompanyRawFiles, CompanyDocument, CompanyLocalDocument]:
    index, raw = BuildMaterialIndex(root)
    index.publish(("600001",), MATERIAL_TIME)
    base = SQLiteCompanyEvidenceReaderFixture(index.facts_path).read(("600001",))[0]
    item = fixtures.DisclosureFixture("field-material", "关于首次回购公司股份的公告", digest="old-record")
    partition = DisclosurePartition("sse", item.published_at.date(), item.published_at.date())
    index.commit_page(partition, DisclosurePage((item,), 1, False), MATERIAL_TIME)
    directory = raw.directory(item)
    directory.mkdir(parents=True)
    partial = directory / "download.part"
    partial.write_bytes(b"%PDF-existing-legacy-field-material")
    local = raw.complete(item, partial)
    index.document_stage(item, "downloaded")
    assert fixtures.DocumentExtraction(MATERIAL_TEXT).text == MATERIAL_TEXT
    assert index.commit_document(item, fixtures.DocumentExtraction(MATERIAL_TEXT), MATERIAL_TIME)
    document = CompanyDocument(item, MATERIAL_TEXT, True)
    extracted = ExtractCompanyEvents((document,), MATERIAL_TIME, CompanyEventPolicyFixture())
    assert len(extracted.positives) == 1
    fact = replace(base, positive_events=extracted.positives, review_reasons=())
    writer = SQLiteCompanyFactsIndexFixture(index.facts_path)
    with SQLiteSession(index.facts_path) as formal:
        parent = ReadCompanyPublicationIdentity(formal)
    body_hash = hashlib.sha256(MATERIAL_TEXT.encode()).digest()
    writer.publish((fact,), {item.identity: item.source}, parent, MATERIAL_TIME,
                   receipts=(CompanyInputReceipt(item.source, item.identity, "600001", item.digest,
                                                 writer.extraction_hash, body_hash, MATERIAL_TIME),))
    with SQLiteSession(index.path) as collected, SQLiteTransaction(collected):
        identifier = collected.run("SELECT id FROM disclosures WHERE source_key=?", (item.identity,)).require_one()[0]
        collected.run("INSERT INTO document_publications VALUES(?,?,?,?,?)",
                      (identifier, "600001", item.digest, writer.extraction_hash, MATERIAL_TIME.isoformat()))
        collected.run_many("INSERT INTO company_field_repairs VALUES(?,?,?,?,?,?,'complete')", (
            (identifier, "600001", item.digest, fact.positive_events[0].event_id, field, "old-field-rule")
            for field in ("actual_pct", "repurchase_purpose")
        ))
    return index, raw, document, local


def RegisterFieldMaterial(index: CompanyResearchFixture, *, extraction_hash: bytes | None = None) -> None:
    with SQLiteSession(index.path) as collected, SQLiteSession(index.facts_path) as formal, SQLiteTransaction(collected):
        RegisterCompanyMaterialDependencies(
            collected, formal, ReadCompanyFactRows(formal, ("600001",)),
            extraction_hash if extraction_hash is not None else index._facts.extraction_hash,
        )


def ReadFieldDependencies(index: CompanyResearchFixture) -> tuple[CompanyMaterialDependency, ...]:
    with SQLiteSession(index.path) as collected:
        return ReadRequiredCompanyMaterialDependencies(collected, index._facts.extraction_hash)
