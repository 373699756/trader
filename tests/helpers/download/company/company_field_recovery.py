"""Field-rule repairs resume through the existing publication and collection owners."""

from dataclasses import replace
from datetime import date

from tests.helpers.download.company import company_evidence as fixtures
from tests.helpers.download.company_resources import (
    CompanyDocumentFilesFixture,
    SQLiteCompanyEvidenceReaderFixture,
    SQLiteCompanyFactsIndexFixture,
)
from tests.helpers.download.configuration import CompanyEventPolicyFixture
from trader.download.domain.company_event_extraction import ExtractCompanyEvents
from trader.download.domain.company_events import (
    CompanyEventStatus,
    CompanyReviewReason,
    CompanyRiskEvent,
    CompanyRiskType,
    CompanySeverityBasis,
    CompanySubject,
    ReductionPlan,
    RepurchasePurpose,
)
from trader.download.domain.company_evidence import CompanyDocument, DisclosurePage, DisclosurePartition
from trader.download.infra.company_facts_index import CompanyInputReceipt, ReadCompanyPublicationIdentity
from trader.infra.sqlite_connection import SQLiteSession, SQLiteTransaction

NOW = fixtures.NOW

_DETAIL = "本公告仅说明该事项的既有安排。相关信息请以本次正式披露为准。本公司将按照相关规定及时披露后续进展情况。"

_PLAN = "本公司控股股东拟减持股份，占公司总股本的比例为2%，减持期间为2026年10月19日至2026年11月19日。" + _DETAIL


def CommitCompanyDocument(index, item, body):
    partition = DisclosurePartition("sse", item.published_at.date(), item.published_at.date())
    index.commit_page(partition, DisclosurePage((item,), 1, False), NOW)
    assert index.commit_document(item, fixtures.DocumentExtraction(body), NOW)


def ReadCompanyFacts(index):
    return SQLiteCompanyEvidenceReaderFixture(index.facts_path).read(("600001",))[0]


def _state(index):
    with SQLiteSession(index.path) as connection:
        return tuple(connection.run(
            "SELECT field,state FROM company_field_repairs ORDER BY field"
        ))


def SeedReductionReceipt(tmp_path, body=_PLAN):
    """Construct an old valid receipt and missing-field fact without using the new parser."""
    index = fixtures.BuildCompanyEvidence(tmp_path)
    item = fixtures.DisclosureFixture("original-plan", "控股股东减持计划公告")
    partition = DisclosurePartition("sse", item.published_at.date(), item.published_at.date())
    index.commit_page(partition, DisclosurePage((item,), 1, False), NOW)
    index.publish(item.codes, NOW)
    facts = ReadCompanyFacts(index)
    event = CompanyRiskEvent(
        "legacy-reduction",
        CompanyRiskType.MAJOR_SHAREHOLDER_REDUCTION,
        4,
        CompanySubject.CONTROLLING_SHAREHOLDER,
        CompanySeverityBasis.HARD,
        None,
        NOW,
        NOW,
        NOW,
        CompanyEventStatus.ONGOING,
        None,
        None,
        "大股东减持",
        (item.identity,),
        ReductionPlan(date(2026, 10, 19), date(2026, 11, 19)),
    )
    legacy = replace(
        facts, risk_events=(event,), pending_document_count=0,
        review_reasons=tuple(review for review in facts.review_reasons if review.evidence_id != item.identity),
    )
    formal_index = SQLiteCompanyFactsIndexFixture(index.facts_path)
    extraction = fixtures.DocumentExtraction(body)
    with SQLiteSession(index.facts_path) as formal:
        parent = ReadCompanyPublicationIdentity(formal)
    formal_index.publish(
        (legacy,), {item.identity: item.source}, parent, NOW,
        receipts=(CompanyInputReceipt(
            item.source, item.identity, item.codes[0], item.digest, formal_index.extraction_hash,
            extraction.payload_hash, NOW,
        ),),
    )
    with SQLiteSession(index.path) as collected, SQLiteTransaction(collected):
        collected.run(
            "UPDATE disclosures SET body_checked=1,body_retained=0,body_hash=? WHERE source=? AND source_key=?",
            (extraction.payload_hash, item.source, item.identity),
        )
        collected.run(
            "INSERT INTO document_publications SELECT id,?,?,?,? FROM disclosures WHERE source=? AND source_key=?",
            (item.codes[0], item.digest, formal_index.extraction_hash, NOW.isoformat(), item.source, item.identity),
        )
    assert ReadCompanyFacts(index).risk_events[0].reduction_plan.planned_ratio_pct is None
    assert _state(index) == ()
    assert not tuple((tmp_path / "text").rglob("*.gz"))
    return index, item


def SeedRepurchaseReceipt(tmp_path, body):
    index = fixtures.BuildCompanyEvidence(tmp_path)
    item = fixtures.DisclosureFixture("purpose-plan", "关于回购股份的公告")
    index.commit_page(
        DisclosurePartition("sse", NOW.date(), NOW.date()), DisclosurePage((item,), 1, False), NOW,
    )
    index.publish(item.codes, NOW)
    facts = ReadCompanyFacts(index)
    extraction = fixtures.DocumentExtraction(body)
    parsed = ExtractCompanyEvents((CompanyDocument(item, extraction.text, True),), NOW, CompanyEventPolicyFixture())
    event = replace(
        parsed.positives[0], measurements=replace(parsed.positives[0].measurements, purpose=RepurchasePurpose.UNKNOWN),
        positive_level=0, level_milestones=(), not_eligible_reason="implementation_or_measurement_unverified",
    )
    review = CompanyReviewReason("positive", "implementation_or_measurement_unverified", item.identity, NOW, "旧规则用途待核验")
    legacy = replace(
        facts, positive_events=(event,), pending_document_count=0,
        review_reasons=(*tuple(r for r in facts.review_reasons if r.evidence_id != item.identity), review),
    )
    body_hash = CompanyDocumentFilesFixture(tmp_path / "text").write(extraction.text)
    formal_index = SQLiteCompanyFactsIndexFixture(index.facts_path)
    with SQLiteSession(index.path) as collected, SQLiteTransaction(collected):
        collected.run("UPDATE disclosures SET body_checked=1,body_retained=1,body_hash=?", (body_hash,))
        collected.run(
            "INSERT INTO company_field_repairs SELECT id,?,record_hash,?,'repurchase_purpose',"
            "'required_field_evidence','pending' FROM disclosures",
            (item.codes[0], event.event_id),
        )
        old_attempts = (CompanyInputReceipt(item.source, item.identity, item.codes[0], item.digest,
            formal_index.extraction_hash, body_hash, NOW, "field_attempted", "required_field_evidence"),)
    with SQLiteSession(index.facts_path) as formal:
        parent = ReadCompanyPublicationIdentity(formal)
    formal_index.publish(
        (legacy,), {item.identity: item.source}, parent, NOW,
        receipts=(CompanyInputReceipt(item.source, item.identity, item.codes[0], item.digest,
                                     formal_index.extraction_hash, body_hash, NOW), *old_attempts),
    )
    with SQLiteSession(index.path) as collected, SQLiteTransaction(collected):
        collected.run("UPDATE company_field_repairs SET state='attempted'")
        collected.run(
            "INSERT INTO document_publications SELECT id,?,?,?,? FROM disclosures",
            (item.codes[0], item.digest, formal_index.extraction_hash, NOW.isoformat()),
        )
    return index, item
