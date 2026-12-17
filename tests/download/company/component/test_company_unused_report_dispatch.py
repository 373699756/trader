from dataclasses import replace
from datetime import timedelta

import pytest

from tests.helpers.download.company.announcement_material import CommitAnnouncement
from tests.helpers.download.company.normalized_round import FinancialObservation, FinancialPage
from tests.helpers.download.company.sync_scope import SYNC_SCOPE
from tests.helpers.download.company.sync_runtime import BuildCompanyRuntime
from tests.helpers.download.configuration import CompanySyncConfigurationFixture
from tests.helpers.shared.configuration import SQLitePolicyFixture
from trader.download.domain.company_evidence import BuildCompanyDocumentPolicies, Disclosure, StructuredCompanyQuery
from trader.download.domain.company_sync import CompanyUnusedReportProgress
from trader.download.infra.company_pipeline_queries import PrepareCompanyPipelineQueries
from trader.download.infra.company_sync_producers import CompanyAnnouncementProducer
from trader.infra.sqlite_connection import SQLiteSession


@pytest.mark.parametrize("complete", (True, False))
@pytest.mark.parametrize("latest_only", (True, False))
def test_only_skip_older_standalone_report_after_complete_publication(tmp_path, complete, latest_only):
    runtime, _, _, physical = BuildCompanyRuntime(tmp_path)
    scope = SYNC_SCOPE
    runtime.initialize(scope.codes, scope.cutoff)
    query = StructuredCompanyQuery("financial", scope.cutoff.date() - timedelta(days=365), scope.cutoff.date())
    observation = FinancialObservation(at=scope.cutoff - timedelta(days=5), cutoff=scope.cutoff, eps=2.0 if complete else None)
    runtime.normalized.accept(query, FinancialPage(observation), scope.codes, scope.cutoff)
    runtime.normalized.normalize(query, scope.codes, scope.cutoff)
    runtime.normalized.publish_normalized(query, scope.codes, scope.cutoff)
    CommitAnnouncement(runtime, "关于报告补充说明的正文。" * 10, key="other-period-correction", title="2026年半年度报告更正公告")

    old = Disclosure("cninfo", "prior-Q3", scope.codes, "2025年第三季度报告", scope.cutoff - timedelta(days=300),
                     "https://example.test/old.pdf", "a" * 64)
    runtime.material.register_disclosures((old,))
    with SQLiteSession(runtime.material.path) as raw:
        raw.run("INSERT OR IGNORE INTO company_document_requirements SELECT id FROM disclosures WHERE source_key=?", (old.identity,))
        if latest_only:
            day = old.published_at.date().isoformat()
            raw.run("INSERT INTO coverage VALUES(?,?,?,?)", ("sse", day, day, old.published_at.isoformat()))

    events = []
    config = CompanySyncConfigurationFixture()
    producer = CompanyAnnouncementProducer(runtime.inputs, runtime.material, runtime._official_source, scope,
        sqlite_policy=SQLitePolicyFixture(), extraction_hash=runtime.facts.extraction_hash, configuration=config,
        policies=BuildCompanyDocumentPolicies(config, "ocr", text_identity="text"),
        wall_clock=lambda: scope.cutoff, observe_download=events.append, latest_only=latest_only)
    producer.freeze_latest_window(scope)
    candidate = producer._new_document(scope, priority_only=False, prefer_unlock=False)
    assert candidate == (None if complete else old)
    assert runtime.material.pending_registered_documents(scope.codes, scope.cutoff) == int(not complete)
    assert events == ([CompanyUnusedReportProgress(old.source, old.identity, old.digest)] if complete else [])
    assert not physical
    previous = runtime.field_watermark(scope, scope.codes, lambda: None)
    with SQLiteSession(runtime.material.path) as raw:
        assert raw.run("SELECT body_checked FROM disclosures WHERE source_key=?", (old.identity,)).require_one()[0] == 0
        if complete:
            raw.run("INSERT INTO document_announcement_numbers "
                    "SELECT id,record_hash,?,'2025-15',0,'number-rule' FROM disclosures WHERE source_key=?",
                    (b"x" * 32, old.identity))
    if complete:
        assert producer._new_document(scope, priority_only=False, prefer_unlock=False) == old
        assert runtime.material.pending_registered_documents(scope.codes, scope.cutoff) == 1
        assert runtime.field_watermark(scope, scope.codes, lambda: None) != previous
        assert not physical


def test_old_report_inventory_reopens_for_same_period_correction_or_annual_contract(tmp_path):
    runtime, reader, _, physical = BuildCompanyRuntime(tmp_path)
    scope = SYNC_SCOPE
    runtime.initialize(scope.codes, scope.cutoff)
    query = StructuredCompanyQuery("financial", scope.cutoff.date() - timedelta(days=365), scope.cutoff.date())
    observation = FinancialObservation(at=scope.cutoff - timedelta(days=5), cutoff=scope.cutoff)
    runtime.normalized.accept(query, FinancialPage(observation), scope.codes, scope.cutoff)
    runtime.normalized.normalize(query, scope.codes, scope.cutoff)
    runtime.normalized.publish_normalized(query, scope.codes, scope.cutoff)
    reports = (
        ("annual", "2025年度报告全文", 220),
        ("first", "2026年第一季度报告", 198),
        ("half", "示例股份：2026年半年度报告", 85),
    )
    originals = tuple(
        Disclosure("cninfo", key, scope.codes, title, scope.cutoff - timedelta(days=days),
                   f"https://example.test/{key}.pdf", "a" * 64)
        for key, title, days in reports
    )
    runtime.material.register_disclosures(originals)
    with SQLiteSession(runtime.material.path) as raw:
        assert raw.run("SELECT COUNT(*) FROM company_document_requirements").require_one()[0] == 0
        raw.run("INSERT OR IGNORE INTO company_document_requirements SELECT id FROM disclosures")
        raw.run("DELETE FROM company_work_policy")
        PrepareCompanyPipelineQueries(raw)
    runtime.material.register_disclosures(tuple(replace(item, digest="b" * 64) for item in originals))
    with SQLiteSession(runtime.material.path) as raw:
        assert raw.run("SELECT COUNT(*) FROM company_document_requirements").require_one()[0] == len(originals)
    assert runtime.material.pending_registered_documents(scope.codes, scope.cutoff) == 0
    CommitAnnouncement(runtime, "一季度报告更正内容。" * 12, key="correction", title="2026年第一季度报告更正公告")
    assert runtime.material.pending_registered_documents(scope.codes, scope.cutoff) == 1
    CommitAnnouncement(
        runtime,
        "证券代码：600001 公告编号：2026-105\n本公司已签订正式合同，合同已生效。合同金额人民币1亿元（不含税）。"
        "本合同的金额与公司2025年度经审计的营业收入进行比较。本公司将严格按照相关法律法规及时履行信息披露义务。",
        key="contract",
        title="关于签订重大合同的公告",
    )
    runtime.prepare_local(
        scope,
        check=lambda: None,
        cancel_requested=lambda: False,
        eligible_codes=scope.codes,
        financial_query=query,
    )
    event, = reader.read(scope.codes)[0].positive_events
    assert event.measurements.reference_report_date.year == 2025
    assert runtime.material.pending_registered_documents(scope.codes, scope.cutoff) == 2
    CommitAnnouncement(runtime, "补充披露两份定期报告有关内容。" * 8, key="joint-correction",
                       title="关于更正2026年第一季度报告和2026年半年度报告的公告")
    assert runtime.material.pending_registered_documents(scope.codes, scope.cutoff) == 3
    assert not physical


@pytest.mark.parametrize("shared_withdrawal", (False, True))
def test_previously_committed_report_cannot_retire_old_material_after_new_withdrawal(tmp_path, shared_withdrawal):
    runtime, _, _, physical = BuildCompanyRuntime(tmp_path)
    scope = SYNC_SCOPE
    runtime.initialize(scope.codes, scope.cutoff)
    query = StructuredCompanyQuery("financial", scope.cutoff.date() - timedelta(days=365), scope.cutoff.date())
    observation = FinancialObservation(at=scope.cutoff - timedelta(days=5), cutoff=scope.cutoff)
    runtime.normalized.accept(query, FinancialPage(observation), scope.codes, scope.cutoff)
    runtime.normalized.normalize(query, scope.codes, scope.cutoff)
    runtime.normalized.publish_normalized(query, scope.codes, scope.cutoff)
    old = Disclosure("cninfo", "prior-Q3", scope.codes, "2025年第三季度报告", scope.cutoff - timedelta(days=300),
                     "https://example.test/old.pdf", "a" * 64)
    later = scope.cutoff + timedelta(hours=1)
    withdrawal = Disclosure("cninfo", "withdrawal", scope.codes, "关于撤回2026年第三季度报告的公告", later,
                            "https://example.test/withdrawal.pdf", "b" * 64)
    earlier = scope.cutoff - timedelta(hours=1)
    runtime.material.register_disclosures((old, withdrawal,
        replace(withdrawal, identity="other-issuer", codes=("600002",), published_at=earlier)))
    if shared_withdrawal:
        runtime.material.register_disclosures((
            replace(withdrawal, identity="multiple-issuers", codes=(*scope.codes, "600002"), published_at=earlier),
        ))
    with SQLiteSession(runtime.material.path) as raw:
        raw.run("INSERT OR IGNORE INTO company_document_requirements SELECT id FROM disclosures WHERE source_key=?", (old.identity,))
    # A shared withdrawal disputes the latest report, even though it cannot
    # establish the issuer's replacement values. An unrelated one does neither.
    assert runtime.material.pending_registered_documents(scope.codes, scope.cutoff) == int(shared_withdrawal)
    assert runtime.material.pending_registered_documents(scope.codes, later) == 1
    assert not physical
