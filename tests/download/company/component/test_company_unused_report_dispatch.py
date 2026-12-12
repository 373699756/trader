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
from trader.download.infra.company_sync_producers import CompanyAnnouncementProducer
from trader.infra.sqlite_connection import SQLiteSession


@pytest.mark.parametrize("complete", (True, False))
def test_fill_only_skips_older_standalone_report_after_complete_publication(tmp_path, complete):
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

    events = []
    config = CompanySyncConfigurationFixture()
    producer = CompanyAnnouncementProducer(runtime.inputs, runtime.material, runtime._official_source, scope,
        sqlite_policy=SQLitePolicyFixture(), extraction_hash=runtime.facts.extraction_hash, configuration=config,
        policies=BuildCompanyDocumentPolicies(config, "ocr", text_identity="text"),
        wall_clock=lambda: scope.cutoff, observe_download=events.append)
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


def test_previously_committed_report_cannot_retire_old_material_after_new_withdrawal(tmp_path):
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
        replace(withdrawal, identity="other-issuer", codes=("600002",), published_at=earlier),
        replace(withdrawal, identity="multiple-issuers", codes=(*scope.codes, "600002"), published_at=earlier)))
    with SQLiteSession(runtime.material.path) as raw:
        raw.run("INSERT OR IGNORE INTO company_document_requirements SELECT id FROM disclosures WHERE source_key=?", (old.identity,))
    assert runtime.material.pending_registered_documents(scope.codes, scope.cutoff) == 0
    assert runtime.material.pending_registered_documents(scope.codes, later) == 1
    assert not physical
